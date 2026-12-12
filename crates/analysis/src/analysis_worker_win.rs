//! Native Windows filesystem and locking primitives for the private analysis
//! worker.
//!
//! The worker never trusts a path after it has been validated.  The volume
//! root and every component down to the job directory are opened relative to
//! the previous handle with `FILE_OPEN_REPARSE_POINT`, without delete sharing,
//! so a junction, symbolic link or directory rename cannot redirect a later
//! operation.  Each opened directory is checked for a reparse attribute, the
//! current-user owner and a private DACL; each opened file must additionally
//! have a single hard link and only its unnamed data stream. The per-job lock
//! is an exclusive `LockFileEx` byte-range lock held by a no-sharing handle;
//! the kernel releases it when the worker dies.
//! New objects are created with a protected current-user/SYSTEM DACL.
//! Existing objects may still have the legacy Administrators and
//! CREATOR OWNER grants.
//!
//! Control files are published by renaming the open temporary file handle
//! after it is flushed.  The destination path is rebuilt from the verified job
//! handle and every ancestor is held without delete sharing.  There is no
//! remove-and-retry fallback. Initial publications never replace. Updates
//! replace only the progress file tracked by this worker's exclusive job lock.

use std::cell::RefCell;
use std::ffi::OsStr;
use std::fs::{File, Metadata};
use std::io::{self, Read, Write};
use std::os::windows::ffi::OsStrExt;
use std::os::windows::fs::MetadataExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle, RawHandle};
use std::path::{Component, Path, PathBuf};
use std::ptr;

use super::{WorkerError, WorkerResult, io_error};

type Handle = RawHandle;
type Dword = u32;
type Bool = i32;
type NtStatus = i32;

const INVALID_HANDLE_VALUE: Handle = -1isize as Handle;

const FILE_READ_DATA: Dword = 0x0000_0001;
const FILE_WRITE_DATA: Dword = 0x0000_0002;
const FILE_ADD_FILE: Dword = 0x0000_0002;
const FILE_ADD_SUBDIRECTORY: Dword = 0x0000_0004;
const FILE_APPEND_DATA: Dword = 0x0000_0004;
const FILE_DELETE_CHILD: Dword = 0x0000_0040;
const FILE_LIST_DIRECTORY: Dword = 0x0000_0001;
const FILE_TRAVERSE: Dword = 0x0000_0020;
const FILE_READ_ATTRIBUTES: Dword = 0x0000_0080;
const FILE_WRITE_ATTRIBUTES: Dword = 0x0000_0100;
const DELETE: Dword = 0x0001_0000;
const READ_CONTROL: Dword = 0x0002_0000;
#[cfg(any(test, feature = "test-support"))]
const WRITE_DAC: Dword = 0x0004_0000;
const SYNCHRONIZE: Dword = 0x0010_0000;

const FILE_SHARE_READ: Dword = 0x0000_0001;
const FILE_SHARE_WRITE: Dword = 0x0000_0002;
const FILE_SHARE_DELETE: Dword = 0x0000_0004;
const DIRECTORY_SHARE: Dword = FILE_SHARE_READ | FILE_SHARE_WRITE;

const OPEN_EXISTING: Dword = 3;

const FILE_ATTRIBUTE_DIRECTORY: Dword = 0x0000_0010;
const FILE_ATTRIBUTE_NORMAL: Dword = 0x0000_0080;
const FILE_ATTRIBUTE_REPARSE_POINT: Dword = 0x0000_0400;
const FILE_FLAG_BACKUP_SEMANTICS: Dword = 0x0200_0000;
const FILE_FLAG_OPEN_REPARSE_POINT: Dword = 0x0020_0000;

const FILE_OPEN: Dword = 1;
const FILE_CREATE: Dword = 2;
const FILE_OPEN_IF: Dword = 3;

const FILE_DIRECTORY_FILE: Dword = 0x0000_0001;
const FILE_NON_DIRECTORY_FILE: Dword = 0x0000_0040;
const FILE_SYNCHRONOUS_IO_NONALERT: Dword = 0x0000_0020;
const FILE_OPEN_REPARSE_POINT: Dword = 0x0020_0000;
const FILE_OPEN_FOR_BACKUP_INTENT: Dword = 0x0000_4000;
const OBJ_CASE_INSENSITIVE: Dword = 0x0000_0040;

const ERROR_FILE_NOT_FOUND: Dword = 2;
const ERROR_PATH_NOT_FOUND: Dword = 3;
const ERROR_ACCESS_DENIED: Dword = 5;
const ERROR_SHARING_VIOLATION: Dword = 32;
const ERROR_LOCK_VIOLATION: Dword = 33;
const ERROR_FILE_EXISTS: Dword = 80;
const ERROR_ALREADY_EXISTS: Dword = 183;

const LOCKFILE_FAIL_IMMEDIATELY: Dword = 0x0000_0001;
const LOCKFILE_EXCLUSIVE_LOCK: Dword = 0x0000_0002;

const FILE_DISPOSITION_INFO_CLASS: Dword = 4;
const FILE_RENAME_INFO_CLASS: Dword = 3;
const FILE_ID_INFO_CLASS: Dword = 18;
const FILE_RENAME_INFO_EX_CLASS: Dword = 22;
const FILE_RENAME_REPLACE_IF_EXISTS: Dword = 1;
const FILE_RENAME_POSIX_SEMANTICS: Dword = 2;
const FILE_STREAM_INFORMATION_CLASS: Dword = 22;

#[cfg(any(test, feature = "test-support"))]
const MOVEFILE_REPLACE_EXISTING: Dword = 0x0000_0001;
#[cfg(any(test, feature = "test-support"))]
const MOVEFILE_WRITE_THROUGH: Dword = 0x0000_0008;

const SE_FILE_OBJECT: Dword = 1;
const OWNER_SECURITY_INFORMATION: Dword = 0x0000_0001;
const DACL_SECURITY_INFORMATION: Dword = 0x0000_0004;
#[cfg(any(test, feature = "test-support"))]
const PROTECTED_DACL_SECURITY_INFORMATION: Dword = 0x8000_0000;
const SE_DACL_PRESENT: u16 = 0x0004;
const SE_DACL_PROTECTED: u16 = 0x1000;
const ACL_REVISION: Dword = 2;
const ACL_SIZE_INFORMATION_CLASS: Dword = 2;
const OBJECT_INHERIT_ACE: Dword = 0x0000_0001;
const CONTAINER_INHERIT_ACE: Dword = 0x0000_0002;
const GENERIC_ALL: Dword = 0x1000_0000;
const TOKEN_QUERY: Dword = 0x0008;
const TOKEN_USER_CLASS: Dword = 1;
const WIN_LOCAL_SYSTEM_SID: Dword = 22;
const WIN_BUILTIN_ADMINISTRATORS_SID: Dword = 26;
const WIN_CREATOR_OWNER_SID: Dword = 3;
const SECURITY_MAX_SID_SIZE: usize = 68;

const ACCESS_ALLOWED_ACE_TYPE: u8 = 0;
const ACCESS_ALLOWED_COMPOUND_ACE_TYPE: u8 = 4;
const ACCESS_ALLOWED_OBJECT_ACE_TYPE: u8 = 5;
const ACCESS_ALLOWED_CALLBACK_ACE_TYPE: u8 = 9;
const ACCESS_ALLOWED_CALLBACK_OBJECT_ACE_TYPE: u8 = 0x0b;
const ACE_OBJECT_TYPE_PRESENT: Dword = 0x0000_0001;
const ACE_INHERITED_OBJECT_TYPE_PRESENT: Dword = 0x0000_0002;

const FILE_NAME_NORMALIZED: Dword = 0x0;
const VOLUME_NAME_DOS: Dword = 0x0;

#[repr(C)]
struct UnicodeString {
    length: u16,
    maximum_length: u16,
    buffer: *mut u16,
}

#[repr(C)]
struct ObjectAttributes {
    length: Dword,
    root_directory: Handle,
    object_name: *mut UnicodeString,
    attributes: Dword,
    security_descriptor: *mut core::ffi::c_void,
    security_quality_of_service: *mut core::ffi::c_void,
}

#[repr(C)]
struct SecurityDescriptor {
    revision: u8,
    reserved: u8,
    control: u16,
    owner: *const u8,
    group: *const u8,
    sacl: *const Dword,
    dacl: *const Dword,
}

#[repr(C)]
struct IoStatusBlock {
    status: NtStatus,
    information: usize,
}

#[repr(C)]
struct FileRenameInfo {
    flags: Dword,
    root_directory: Handle,
    file_name_length: Dword,
    file_name: [u16; 1],
}

#[repr(C)]
#[derive(PartialEq, Eq)]
struct FileIdInfo {
    volume_serial_number: u64,
    file_id: [u8; 16],
}

#[repr(C)]
struct FileDispositionInfo {
    delete_file: u8,
}

const UNNAMED_DATA_STREAM: [u16; 7] = [
    ':' as u16, ':' as u16, '$' as u16, 'D' as u16, 'A' as u16, 'T' as u16, 'A' as u16,
];

#[repr(C)]
struct FileStreamInformation {
    next_entry_offset: Dword,
    stream_name_length: Dword,
    stream_size: i64,
    stream_allocation_size: i64,
    stream_name: [u16; UNNAMED_DATA_STREAM.len()],
}

#[repr(C)]
struct ByHandleFileInformation {
    file_attributes: Dword,
    creation_time_low: Dword,
    creation_time_high: Dword,
    last_access_time_low: Dword,
    last_access_time_high: Dword,
    last_write_time_low: Dword,
    last_write_time_high: Dword,
    volume_serial_number: Dword,
    file_size_high: Dword,
    file_size_low: Dword,
    number_of_links: Dword,
    file_index_high: Dword,
    file_index_low: Dword,
}

#[repr(C)]
struct Overlapped {
    internal: usize,
    internal_high: usize,
    offset: Dword,
    offset_high: Dword,
    event: Handle,
}

#[repr(C)]
struct AclSizeInformation {
    ace_count: Dword,
    acl_bytes_in_use: Dword,
    acl_bytes_free: Dword,
}

#[repr(C)]
struct AceHeader {
    ace_type: u8,
    ace_flags: u8,
    ace_size: u16,
}

#[repr(C)]
struct SidAndAttributes {
    sid: *mut core::ffi::c_void,
    attributes: Dword,
}

#[repr(C)]
struct TokenUser {
    user: SidAndAttributes,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn CreateFileW(
        name: *const u16,
        access: Dword,
        share: Dword,
        security_attributes: *mut core::ffi::c_void,
        disposition: Dword,
        flags: Dword,
        template: Handle,
    ) -> Handle;
    fn GetCurrentProcess() -> Handle;
    fn CloseHandle(handle: Handle) -> Bool;
    fn GetLastError() -> Dword;
    fn GetFileInformationByHandle(
        handle: Handle,
        information: *mut ByHandleFileInformation,
    ) -> Bool;
    fn GetFileInformationByHandleEx(
        handle: Handle,
        class: Dword,
        information: *mut core::ffi::c_void,
        size: Dword,
    ) -> Bool;
    fn GetFinalPathNameByHandleW(
        handle: Handle,
        path: *mut u16,
        path_length: Dword,
        flags: Dword,
    ) -> Dword;
    fn SetFileInformationByHandle(
        handle: Handle,
        class: Dword,
        information: *mut core::ffi::c_void,
        size: Dword,
    ) -> Bool;
    fn LockFileEx(
        handle: Handle,
        flags: Dword,
        reserved: Dword,
        low: Dword,
        high: Dword,
        overlapped: *mut Overlapped,
    ) -> Bool;
    fn FlushFileBuffers(handle: Handle) -> Bool;
    #[cfg(any(test, feature = "test-support"))]
    fn MoveFileExW(source: *const u16, destination: *const u16, flags: Dword) -> Bool;
}

#[link(name = "ntdll")]
unsafe extern "system" {
    fn NtCreateFile(
        handle: *mut Handle,
        access: Dword,
        attributes: *mut ObjectAttributes,
        io_status: *mut IoStatusBlock,
        allocation_size: *mut i64,
        file_attributes: Dword,
        share: Dword,
        disposition: Dword,
        options: Dword,
        ea_buffer: *mut core::ffi::c_void,
        ea_length: Dword,
    ) -> NtStatus;
    fn RtlNtStatusToDosError(status: NtStatus) -> Dword;
    fn NtQueryInformationFile(
        handle: Handle,
        io_status: *mut IoStatusBlock,
        information: *mut core::ffi::c_void,
        length: Dword,
        class: Dword,
    ) -> NtStatus;
}

#[link(name = "advapi32")]
unsafe extern "system" {
    fn OpenProcessToken(process: Handle, access: Dword, token: *mut Handle) -> Bool;
    fn GetTokenInformation(
        token: Handle,
        class: Dword,
        information: *mut core::ffi::c_void,
        length: Dword,
        returned: *mut Dword,
    ) -> Bool;
    fn CreateWellKnownSid(
        kind: Dword,
        domain: *mut core::ffi::c_void,
        sid: *mut core::ffi::c_void,
        size: *mut Dword,
    ) -> Bool;
    fn GetSecurityInfo(
        handle: Handle,
        object_type: Dword,
        security_information: Dword,
        owner: *mut *mut core::ffi::c_void,
        group: *mut *mut core::ffi::c_void,
        dacl: *mut *mut core::ffi::c_void,
        sacl: *mut *mut core::ffi::c_void,
        descriptor: *mut *mut core::ffi::c_void,
    ) -> Dword;
    #[cfg(any(test, feature = "test-support"))]
    fn SetSecurityInfo(
        handle: Handle,
        object_type: Dword,
        security_information: Dword,
        owner: *mut core::ffi::c_void,
        group: *mut core::ffi::c_void,
        dacl: *mut core::ffi::c_void,
        sacl: *mut core::ffi::c_void,
    ) -> Dword;
    fn InitializeAcl(acl: *mut core::ffi::c_void, length: Dword, revision: Dword) -> Bool;
    fn AddAccessAllowedAceEx(
        acl: *mut core::ffi::c_void,
        revision: Dword,
        ace_flags: Dword,
        access_mask: Dword,
        sid: *mut core::ffi::c_void,
    ) -> Bool;
    #[cfg(any(test, feature = "test-support"))]
    fn AddConditionalAce(
        acl: *mut core::ffi::c_void,
        revision: Dword,
        ace_flags: Dword,
        ace_type: u8,
        access_mask: Dword,
        sid: *mut core::ffi::c_void,
        condition: *mut u16,
        length: *mut Dword,
    ) -> Bool;
    fn GetAclInformation(
        acl: *mut core::ffi::c_void,
        information: *mut core::ffi::c_void,
        length: Dword,
        class: Dword,
    ) -> Bool;
    fn GetAce(acl: *mut core::ffi::c_void, index: Dword, ace: *mut *mut core::ffi::c_void) -> Bool;
    fn EqualSid(first: *mut core::ffi::c_void, second: *mut core::ffi::c_void) -> Bool;
    fn GetLengthSid(sid: *mut core::ffi::c_void) -> Dword;
    fn LocalFree(memory: *mut core::ffi::c_void) -> *mut core::ffi::c_void;
}

fn wide(value: &OsStr) -> Vec<u16> {
    value.encode_wide().chain(Some(0)).collect()
}

fn worker_path(context: &str, code: Dword) -> WorkerError {
    if code == ERROR_FILE_NOT_FOUND || code == ERROR_PATH_NOT_FOUND {
        WorkerError::new("unavailable", format!("{context} is not available."))
    } else if code == ERROR_ACCESS_DENIED {
        WorkerError::new(
            "path_denied",
            format!("{context} is not privately accessible."),
        )
    } else {
        io_error(context, io::Error::from_raw_os_error(code as i32))
    }
}

fn nt_code(status: NtStatus) -> Dword {
    unsafe { RtlNtStatusToDosError(status) }
}

fn nt_open(
    parent: Handle,
    name: &str,
    access: Dword,
    share: Dword,
    disposition: Dword,
    options: Dword,
    file_attributes: Dword,
) -> Result<File, Dword> {
    // Apply the protected DACL at creation, rather than inheriting a legacy
    // parent ACL even briefly. FILE_OPEN_IF leaves existing objects unchanged.
    let security = if disposition == FILE_OPEN {
        None
    } else {
        Some(
            creation_acl(options & FILE_DIRECTORY_FILE != 0).map_err(|error| {
                error.raw_os_error().unwrap_or(ERROR_ACCESS_DENIED as i32) as Dword
            })?,
        )
    };
    let mut descriptor = security.as_ref().map(|(user, acl)| SecurityDescriptor {
        revision: 1,
        reserved: 0,
        control: SE_DACL_PRESENT | SE_DACL_PROTECTED,
        owner: user.as_ptr(),
        group: ptr::null(),
        sacl: ptr::null(),
        dacl: acl.as_ptr(),
    });
    let mut name_wide: Vec<u16> = name.encode_utf16().collect();
    let mut unicode = UnicodeString {
        length: (name_wide.len() * 2) as u16,
        maximum_length: (name_wide.len() * 2) as u16,
        buffer: name_wide.as_mut_ptr(),
    };
    let mut attributes = ObjectAttributes {
        length: std::mem::size_of::<ObjectAttributes>() as Dword,
        root_directory: parent,
        object_name: &mut unicode,
        attributes: OBJ_CASE_INSENSITIVE,
        security_descriptor: descriptor.as_mut().map_or(ptr::null_mut(), |descriptor| {
            ptr::from_mut(descriptor).cast()
        }),
        security_quality_of_service: ptr::null_mut(),
    };
    let mut io_status = IoStatusBlock {
        status: 0,
        information: 0,
    };
    let mut handle: Handle = ptr::null_mut();
    let status = unsafe {
        NtCreateFile(
            &mut handle,
            access,
            &mut attributes,
            &mut io_status,
            ptr::null_mut(),
            file_attributes,
            share,
            disposition,
            options,
            ptr::null_mut(),
            0,
        )
    };
    if status < 0 {
        return Err(nt_code(status));
    }
    if handle.is_null() || handle == INVALID_HANDLE_VALUE {
        return Err(ERROR_ACCESS_DENIED);
    }
    Ok(unsafe { File::from_raw_handle(handle) })
}

#[cfg(any(test, feature = "test-support"))]
fn open_absolute_directory(path: &Path, write_dac: bool, share: Dword) -> io::Result<File> {
    let name = wide(path.as_os_str());
    let access = FILE_LIST_DIRECTORY
        | FILE_TRAVERSE
        | FILE_ADD_FILE
        | FILE_ADD_SUBDIRECTORY
        | FILE_DELETE_CHILD
        | FILE_READ_ATTRIBUTES
        | READ_CONTROL
        | SYNCHRONIZE
        | if write_dac { WRITE_DAC } else { 0 };
    let handle = unsafe {
        CreateFileW(
            name.as_ptr(),
            access,
            share,
            ptr::null_mut(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            ptr::null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE {
        return Err(io::Error::from_raw_os_error(
            unsafe { GetLastError() } as i32
        ));
    }
    Ok(unsafe { File::from_raw_handle(handle) })
}

fn open_absolute_ancestor_directory(path: &Path, share: Dword) -> io::Result<File> {
    let name = wide(path.as_os_str());
    let access =
        FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE;
    let handle = unsafe {
        CreateFileW(
            name.as_ptr(),
            access,
            share,
            ptr::null_mut(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            ptr::null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE {
        return Err(io::Error::from_raw_os_error(
            unsafe { GetLastError() } as i32
        ));
    }
    Ok(unsafe { File::from_raw_handle(handle) })
}

fn open_relative_directory(
    parent: &File,
    name: &str,
    create: bool,
    share: Dword,
) -> WorkerResult<File> {
    let access = FILE_LIST_DIRECTORY
        | FILE_TRAVERSE
        | FILE_ADD_FILE
        | FILE_ADD_SUBDIRECTORY
        | FILE_DELETE_CHILD
        | FILE_READ_ATTRIBUTES
        | READ_CONTROL
        | SYNCHRONIZE;
    let disposition = if create { FILE_OPEN_IF } else { FILE_OPEN };
    let file = nt_open(
        parent.as_raw_handle(),
        name,
        access,
        share,
        disposition,
        FILE_DIRECTORY_FILE
            | FILE_OPEN_REPARSE_POINT
            | FILE_OPEN_FOR_BACKUP_INTENT
            | FILE_SYNCHRONOUS_IO_NONALERT,
        FILE_ATTRIBUTE_DIRECTORY,
    )
    .map_err(|code| worker_path(&format!("A private worker directory '{name}'"), code))?;
    verify_private_directory(&file)?;
    Ok(file)
}

fn open_relative_ancestor(parent: &File, name: &str, share: Dword) -> WorkerResult<File> {
    let access =
        FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE;
    let file = nt_open(
        parent.as_raw_handle(),
        name,
        access,
        share,
        FILE_OPEN,
        FILE_DIRECTORY_FILE
            | FILE_OPEN_REPARSE_POINT
            | FILE_OPEN_FOR_BACKUP_INTENT
            | FILE_SYNCHRONOUS_IO_NONALERT,
        FILE_ATTRIBUTE_DIRECTORY,
    )
    .map_err(|code| worker_path("A bridge path component", code))?;
    verify_plain_directory(&file)?;
    Ok(file)
}

fn verify_plain_directory(file: &File) -> WorkerResult<()> {
    let metadata = file
        .metadata()
        .map_err(|error| io_error("Could not inspect a bridge path component", error))?;
    if !metadata.is_dir() || metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(WorkerError::new(
            "path_denied",
            "A bridge path component is not a plain directory.",
        ));
    }
    Ok(())
}

fn verify_private_directory(file: &File) -> WorkerResult<()> {
    let metadata = file
        .metadata()
        .map_err(|error| io_error("Could not inspect a private worker directory", error))?;
    if !metadata.is_dir() || metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(WorkerError::new(
            "path_denied",
            "A private worker path component is not a plain directory.",
        ));
    }
    verify_private_security(file.as_raw_handle(), true).map_err(|error| {
        if error.code == "io" {
            error
        } else {
            WorkerError::new(
                "path_denied",
                "A private worker directory is not controlled by the current user.",
            )
        }
    })
}

fn verify_private_file(file: &File, what: &str) -> WorkerResult<Metadata> {
    let metadata = file
        .metadata()
        .map_err(|error| io_error("Could not inspect a private worker file", error))?;
    if metadata.is_dir() || metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(WorkerError::new(
            "path_denied",
            format!("{what} is not a plain regular file."),
        ));
    }
    let mut information: ByHandleFileInformation = unsafe { std::mem::zeroed() };
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut information) } == 0 {
        return Err(io_error(
            "Could not inspect a private worker file",
            io::Error::last_os_error(),
        ));
    }
    if information.number_of_links != 1 {
        return Err(WorkerError::new(
            "path_denied",
            format!("{what} is linked more than once."),
        ));
    }
    verify_private_security(file.as_raw_handle(), false).map_err(|error| {
        if error.code == "io" {
            error
        } else {
            WorkerError::new(
                "path_denied",
                format!("{what} is not controlled by the current user."),
            )
        }
    })?;
    verify_unnamed_stream(file, what)?;
    Ok(metadata)
}

fn verify_unnamed_stream(file: &File, what: &str) -> WorkerResult<()> {
    // The only accepted inventory fits in one entry. A truncated, oversized,
    // unsupported or otherwise uninspectable inventory must never be treated
    // as proof that the file can be read, replaced or deleted.
    let mut information: FileStreamInformation = unsafe { std::mem::zeroed() };
    let mut io_status = IoStatusBlock {
        status: 0,
        information: 0,
    };
    let status = unsafe {
        NtQueryInformationFile(
            file.as_raw_handle(),
            &mut io_status,
            (&mut information as *mut FileStreamInformation).cast(),
            std::mem::size_of::<FileStreamInformation>() as Dword,
            FILE_STREAM_INFORMATION_CLASS,
        )
    };
    let name_bytes = std::mem::size_of_val(&UNNAMED_DATA_STREAM);
    let expected_extent = std::mem::offset_of!(FileStreamInformation, stream_name) + name_bytes;
    if status != 0
        || !(expected_extent..=std::mem::size_of::<FileStreamInformation>())
            .contains(&io_status.information)
        || information.next_entry_offset != 0
        || information.stream_name_length as usize != name_bytes
        || information.stream_name != UNNAMED_DATA_STREAM
    {
        return Err(WorkerError::new(
            "path_denied",
            format!("{what} has alternate data streams or an unreadable stream inventory."),
        ));
    }
    Ok(())
}

fn current_user_sid() -> io::Result<Vec<u8>> {
    let mut token: Handle = ptr::null_mut();
    let opened = unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) };
    if opened == 0 {
        return Err(io::Error::last_os_error());
    }
    let mut buffer = vec![0_u64; 64];
    let mut returned = 0_u32;
    let result = unsafe {
        GetTokenInformation(
            token,
            TOKEN_USER_CLASS,
            buffer.as_mut_ptr() as *mut core::ffi::c_void,
            (buffer.len() * std::mem::size_of::<u64>()) as Dword,
            &mut returned,
        )
    };
    unsafe {
        CloseHandle(token);
    }
    if result == 0 {
        return Err(io::Error::last_os_error());
    }
    let user = unsafe { &*(buffer.as_ptr() as *const TokenUser) };
    if user.user.sid.is_null() {
        return Err(io::Error::from_raw_os_error(ERROR_ACCESS_DENIED as i32));
    }
    let length = unsafe { GetLengthSid(user.user.sid) } as usize;
    if length == 0 || length > 256 {
        return Err(io::Error::from_raw_os_error(ERROR_ACCESS_DENIED as i32));
    }
    let mut sid = vec![0_u8; length];
    unsafe {
        ptr::copy_nonoverlapping(user.user.sid as *const u8, sid.as_mut_ptr(), length);
    }
    Ok(sid)
}

fn well_known_sid(kind: Dword) -> io::Result<Vec<u8>> {
    let mut storage = [0_u32; (SECURITY_MAX_SID_SIZE + 3) / 4];
    let mut size = SECURITY_MAX_SID_SIZE as Dword;
    let created = unsafe {
        CreateWellKnownSid(
            kind,
            ptr::null_mut(),
            storage.as_mut_ptr() as *mut core::ffi::c_void,
            &mut size,
        )
    };
    if created == 0 {
        return Err(io::Error::last_os_error());
    }
    let mut sid = vec![0_u8; size as usize];
    unsafe {
        ptr::copy_nonoverlapping(
            storage.as_ptr() as *const u8,
            sid.as_mut_ptr(),
            size as usize,
        );
    }
    Ok(sid)
}

fn legacy_validation_sids() -> io::Result<(Vec<u8>, Vec<u8>, Vec<u8>, Vec<u8>)> {
    Ok((
        current_user_sid()?,
        well_known_sid(WIN_LOCAL_SYSTEM_SID)?,
        well_known_sid(WIN_BUILTIN_ADMINISTRATORS_SID)?,
        well_known_sid(WIN_CREATOR_OWNER_SID)?,
    ))
}

fn creation_acl(directory: bool) -> io::Result<(Vec<u8>, [u32; 256])> {
    let user = current_user_sid()?;
    let system = well_known_sid(WIN_LOCAL_SYSTEM_SID)?;
    // The buffer is word-aligned; AddAccessAllowedAceEx requires a writable ACL
    // with enough room for the SIDs and their ACE headers.
    let mut storage = [0_u32; 256];
    let acl = storage.as_mut_ptr() as *mut core::ffi::c_void;
    let length = (storage.len() * std::mem::size_of::<u32>()) as Dword;
    if unsafe { InitializeAcl(acl, length, ACL_REVISION) } == 0 {
        return Err(io::Error::last_os_error());
    }
    let inheritance = if directory {
        OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
    } else {
        0
    };
    for sid in [&user, &system] {
        let added = unsafe {
            AddAccessAllowedAceEx(
                acl,
                ACL_REVISION,
                inheritance,
                GENERIC_ALL,
                sid.as_ptr() as *mut core::ffi::c_void,
            )
        };
        if added == 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok((user, storage))
}

#[cfg(any(test, feature = "test-support"))]
fn set_private_dacl(handle: Handle, storage: &mut [u32; 256]) -> io::Result<()> {
    let result = unsafe {
        SetSecurityInfo(
            handle,
            SE_FILE_OBJECT,
            DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
            ptr::null_mut(),
            ptr::null_mut(),
            storage.as_mut_ptr().cast(),
            ptr::null_mut(),
        )
    };
    if result != 0 {
        return Err(io::Error::from_raw_os_error(result as i32));
    }
    Ok(())
}

fn verify_private_security(handle: Handle, directory: bool) -> WorkerResult<()> {
    let (user, system, administrators, creator_owner) = legacy_validation_sids()
        .map_err(|error| io_error("Could not resolve the private worker owner", error))?;
    let mut owner: *mut core::ffi::c_void = ptr::null_mut();
    let mut group: *mut core::ffi::c_void = ptr::null_mut();
    let mut dacl: *mut core::ffi::c_void = ptr::null_mut();
    let mut sacl: *mut core::ffi::c_void = ptr::null_mut();
    let mut descriptor: *mut core::ffi::c_void = ptr::null_mut();
    let result = unsafe {
        GetSecurityInfo(
            handle,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            &mut owner,
            &mut group,
            &mut dacl,
            &mut sacl,
            &mut descriptor,
        )
    };
    if result != 0 {
        return Err(WorkerError::new(
            "path_denied",
            format!(
                "Could not inspect a private worker {} security descriptor.",
                if directory { "directory" } else { "file" }
            ),
        ));
    }
    let outcome = (|| {
        if owner.is_null()
            || unsafe { EqualSid(owner, user.as_ptr() as *mut core::ffi::c_void) } == 0
        {
            return Err(WorkerError::new(
                "path_denied",
                "A private worker object is not owned by the current user.",
            ));
        }
        if dacl.is_null() {
            return Err(WorkerError::new(
                "path_denied",
                "A private worker object has no protected DACL.",
            ));
        }
        let mut size = AclSizeInformation {
            ace_count: 0,
            acl_bytes_in_use: 0,
            acl_bytes_free: 0,
        };
        let got = unsafe {
            GetAclInformation(
                dacl,
                &mut size as *mut AclSizeInformation as *mut core::ffi::c_void,
                std::mem::size_of::<AclSizeInformation>() as Dword,
                ACL_SIZE_INFORMATION_CLASS,
            )
        };
        if got == 0 {
            return Err(WorkerError::new(
                "path_denied",
                "A private worker object has an unreadable DACL.",
            ));
        }
        for index in 0..size.ace_count {
            let mut ace: *mut core::ffi::c_void = ptr::null_mut();
            if unsafe { GetAce(dacl, index, &mut ace) } == 0 || ace.is_null() {
                return Err(WorkerError::new(
                    "path_denied",
                    "A private worker object has an unreadable DACL.",
                ));
            }
            let header = unsafe { &*(ace as *const AceHeader) };
            if header.ace_size < 8 {
                return Err(WorkerError::new(
                    "path_denied",
                    "A private worker object has a malformed DACL.",
                ));
            }
            if header.ace_type == ACCESS_ALLOWED_COMPOUND_ACE_TYPE {
                return Err(WorkerError::new(
                    "path_denied",
                    "A private worker object has an unsupported access-allowing ACE.",
                ));
            }
            let allowed = matches!(
                header.ace_type,
                ACCESS_ALLOWED_ACE_TYPE
                    | ACCESS_ALLOWED_OBJECT_ACE_TYPE
                    | ACCESS_ALLOWED_CALLBACK_ACE_TYPE
                    | ACCESS_ALLOWED_CALLBACK_OBJECT_ACE_TYPE
            );
            if !allowed {
                continue;
            }
            let base = ace as *const u8;
            let mask = unsafe { ptr::read_unaligned(base.add(4) as *const Dword) };
            if mask == 0 {
                continue;
            }
            let sid_offset = if matches!(
                header.ace_type,
                ACCESS_ALLOWED_OBJECT_ACE_TYPE | ACCESS_ALLOWED_CALLBACK_OBJECT_ACE_TYPE
            ) {
                if header.ace_size < 12 {
                    return Err(WorkerError::new(
                        "path_denied",
                        "A private worker object has a malformed DACL.",
                    ));
                }
                let flags = unsafe { ptr::read_unaligned(base.add(8) as *const Dword) };
                let mut offset = 12_usize;
                if flags & ACE_OBJECT_TYPE_PRESENT != 0 {
                    offset += 16;
                }
                if flags & ACE_INHERITED_OBJECT_TYPE_PRESENT != 0 {
                    offset += 16;
                }
                offset
            } else {
                8
            };
            if sid_offset + 8 > header.ace_size as usize {
                return Err(WorkerError::new(
                    "path_denied",
                    "A private worker object has a malformed DACL.",
                ));
            }
            let sid = unsafe { base.add(sid_offset) as *mut core::ffi::c_void };
            let sid_length = unsafe { GetLengthSid(sid) } as usize;
            if sid_length < 8 || sid_offset + sid_length > header.ace_size as usize {
                return Err(WorkerError::new(
                    "path_denied",
                    "A private worker object has a malformed DACL.",
                ));
            }
            let trusted = [&user, &system, &administrators, &creator_owner]
                .iter()
                .any(|known| unsafe {
                    EqualSid(sid, known.as_ptr() as *mut core::ffi::c_void) != 0
                });
            if !trusted {
                return Err(WorkerError::new(
                    "path_denied",
                    "A private worker object grants access to another principal.",
                ));
            }
        }
        Ok(())
    })();
    if !descriptor.is_null() {
        unsafe {
            LocalFree(descriptor);
        }
    }
    outcome
}

fn final_path(file: &File) -> WorkerResult<PathBuf> {
    let mut buffer = vec![0_u16; 32_768];
    let length = unsafe {
        GetFinalPathNameByHandleW(
            file.as_raw_handle(),
            buffer.as_mut_ptr(),
            buffer.len() as Dword,
            FILE_NAME_NORMALIZED | VOLUME_NAME_DOS,
        )
    };
    if length == 0 || length as usize >= buffer.len() {
        return Err(io_error(
            "Could not resolve the current private worker directory",
            io::Error::last_os_error(),
        ));
    }
    let canonical = String::from_utf16_lossy(&buffer[..length as usize]);
    let canonical = canonical
        .strip_prefix(r"\\?\UNC\")
        .map(|rest| format!(r"\\{rest}"))
        .or_else(|| canonical.strip_prefix(r"\\?\").map(ToOwned::to_owned))
        .unwrap_or(canonical);
    Ok(PathBuf::from(canonical))
}

fn open_existing_relative(
    parent: &File,
    name: &str,
    access: Dword,
    share: Dword,
) -> WorkerResult<Option<File>> {
    match nt_open(
        parent.as_raw_handle(),
        name,
        access,
        share,
        FILE_OPEN,
        FILE_NON_DIRECTORY_FILE | FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT,
        FILE_ATTRIBUTE_NORMAL,
    ) {
        Ok(file) => Ok(Some(file)),
        Err(ERROR_FILE_NOT_FOUND | ERROR_PATH_NOT_FOUND) => Ok(None),
        Err(code) => Err(worker_path("A private worker file", code)),
    }
}

fn read_handle(mut file: File, what: &str, limit: u64) -> WorkerResult<Vec<u8>> {
    let metadata = verify_private_file(&file, what)?;
    if metadata.file_size() > limit {
        return Err(WorkerError::new(
            "limit",
            format!("{what} exceeds its size limit."),
        ));
    }
    let mut bytes = Vec::new();
    (&mut file)
        .take(limit.saturating_add(1))
        .read_to_end(&mut bytes)
        .map_err(|error| io_error("Could not read a private worker file", error))?;
    if bytes.len() as u64 > limit {
        return Err(WorkerError::new(
            "limit",
            format!("{what} exceeds its size limit."),
        ));
    }
    Ok(bytes)
}

fn delete_relative(parent: &File, name: &str) -> WorkerResult<()> {
    let Some(file) = open_existing_relative(
        parent,
        name,
        DELETE | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
        FILE_SHARE_READ,
    )?
    else {
        return Ok(());
    };
    verify_private_file(&file, "A private worker file")?;
    let info = FileDispositionInfo { delete_file: 1 };
    let result = unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle(),
            FILE_DISPOSITION_INFO_CLASS,
            &info as *const FileDispositionInfo as *mut core::ffi::c_void,
            std::mem::size_of::<FileDispositionInfo>() as Dword,
        )
    };
    if result == 0 {
        return Err(io_error(
            "Could not remove a private worker file",
            io::Error::last_os_error(),
        ));
    }
    Ok(())
}

fn file_id(file: &File) -> WorkerResult<FileIdInfo> {
    let mut id = FileIdInfo {
        volume_serial_number: 0,
        file_id: [0; 16],
    };
    let result = unsafe {
        GetFileInformationByHandleEx(
            file.as_raw_handle(),
            FILE_ID_INFO_CLASS,
            (&mut id as *mut FileIdInfo).cast(),
            std::mem::size_of::<FileIdInfo>() as Dword,
        )
    };
    if result == 0 {
        return Err(io_error(
            "Could not identify worker progress",
            io::Error::last_os_error(),
        ));
    }
    Ok(id)
}

fn rename_handle(file: &File, destination: &Path, update: bool) -> io::Result<()> {
    let file_name: Vec<u16> = destination.as_os_str().encode_wide().collect();
    if file_name.is_empty() {
        return Err(io::Error::from_raw_os_error(ERROR_FILE_NOT_FOUND as i32));
    }
    // `FILE_RENAME_INFO` includes `FileName[1]`; pass the struct size plus the
    // full name so no Windows version reads past the supplied buffer.
    let header_size = std::mem::offset_of!(FileRenameInfo, file_name);
    let size = std::mem::size_of::<FileRenameInfo>() + file_name.len() * 2;
    let mut buffer = vec![0_u8; size];
    let class = if update {
        let flags = FILE_RENAME_REPLACE_IF_EXISTS | FILE_RENAME_POSIX_SEMANTICS;
        buffer[..std::mem::size_of::<Dword>()].copy_from_slice(&flags.to_ne_bytes());
        FILE_RENAME_INFO_EX_CLASS
    } else {
        FILE_RENAME_INFO_CLASS // ReplaceIfExists is FALSE.
    };
    unsafe {
        (buffer
            .as_mut_ptr()
            .add(std::mem::offset_of!(FileRenameInfo, root_directory)) as *mut Handle)
            .write_unaligned(ptr::null_mut());
        (buffer
            .as_mut_ptr()
            .add(std::mem::offset_of!(FileRenameInfo, file_name_length)) as *mut Dword)
            .write_unaligned((file_name.len() * 2) as Dword);
        ptr::copy_nonoverlapping(
            file_name.as_ptr() as *const u8,
            buffer.as_mut_ptr().add(header_size),
            file_name.len() * 2,
        );
    }
    let result = unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle(),
            class,
            buffer.as_mut_ptr() as *mut core::ffi::c_void,
            size as Dword,
        )
    };
    if result == 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn flush_directory(file: &File) {
    unsafe {
        FlushFileBuffers(file.as_raw_handle());
    }
}

fn normalize_absolute(path: &Path) -> WorkerResult<PathBuf> {
    if !path.is_absolute() {
        return Err(WorkerError::new(
            "invalid_request",
            "The bridge directory must be absolute.",
        ));
    }
    std::path::absolute(path)
        .map_err(|error| io_error("Could not normalize the bridge directory", error))
}

/// An opened private directory below the bridge root.
struct SecureDirectory {
    handle: File,
}

impl SecureDirectory {
    fn new(handle: File) -> Self {
        Self { handle }
    }

    fn child(&self, name: &str, create: bool, share: Dword) -> WorkerResult<Self> {
        let handle = open_relative_directory(&self.handle, name, create, share)?;
        Ok(Self { handle })
    }

    fn ancestor(&self, name: &str, share: Dword) -> WorkerResult<Self> {
        let handle = open_relative_ancestor(&self.handle, name, share)?;
        Ok(Self { handle })
    }

    fn handle(&self) -> &File {
        &self.handle
    }
}

/// Open every component from the volume root down to the bridge directory.
/// Ancestors are opened relative to the previous handle with reparse-point
/// access and without delete sharing, so no path component can be renamed or
/// substituted while the worker runs.  Only the bridge directory itself is
/// required to be a private current-user directory.
fn open_bridge_chain(
    bridge_dir: &Path,
    share: Dword,
) -> WorkerResult<(Vec<SecureDirectory>, SecureDirectory)> {
    let normalized = normalize_absolute(bridge_dir)?;
    let mut prefix = None;
    let mut has_root = false;
    let mut names = Vec::new();
    for component in normalized.components() {
        match component {
            Component::Prefix(value) => prefix = Some(value.as_os_str().to_os_string()),
            Component::RootDir => has_root = true,
            Component::Normal(value) => names.push(value.to_os_string()),
            Component::CurDir => {}
            Component::ParentDir => {
                return Err(WorkerError::new(
                    "path_denied",
                    "The bridge directory contains an unresolved parent component.",
                ));
            }
        }
    }
    let prefix = prefix.ok_or_else(|| {
        WorkerError::new("invalid_request", "The bridge directory must be absolute.")
    })?;
    if !has_root || names.is_empty() {
        return Err(WorkerError::new(
            "path_denied",
            "The bridge directory must be a directory below a volume root.",
        ));
    }
    let mut root = prefix.into_string().map_err(|_| {
        WorkerError::new(
            "path_denied",
            "The bridge volume path is not valid Unicode.",
        )
    })?;
    if !root.ends_with('\\') {
        root.push('\\');
    }
    let root_path = Path::new(&root);
    let root_handle = open_absolute_ancestor_directory(root_path, share).map_err(|error| {
        if error.kind() == io::ErrorKind::NotFound {
            WorkerError::new("unavailable", "The bridge directory is not available.")
        } else {
            worker_path(
                "The bridge directory",
                error.raw_os_error().unwrap_or(0) as Dword,
            )
        }
    })?;
    verify_plain_directory(&root_handle)?;
    let mut ancestors = vec![SecureDirectory::new(root_handle)];

    let bridge_name = names
        .pop()
        .and_then(|name| name.into_string().ok())
        .ok_or_else(|| {
            WorkerError::new(
                "path_denied",
                "A bridge path component is not valid Unicode.",
            )
        })?;
    for name in &names {
        let name = name.to_str().ok_or_else(|| {
            WorkerError::new(
                "path_denied",
                "A bridge path component is not valid Unicode.",
            )
        })?;
        let next = ancestors
            .last()
            .expect("root handle")
            .ancestor(name, share)?;
        ancestors.push(next);
    }
    let bridge = ancestors
        .last()
        .expect("root handle")
        .child(&bridge_name, false, share)?;
    Ok((ancestors, bridge))
}

/// Opened handles for the complete private job path.
pub(crate) struct JobHandles {
    _ancestors: Vec<SecureDirectory>,
    _bridge: SecureDirectory,
    instances: SecureDirectory,
    _instance: SecureDirectory,
    _artifact_root: SecureDirectory,
    job: SecureDirectory,
    manifest_name: String,
}

impl JobHandles {
    pub(crate) fn open(
        bridge_dir: &Path,
        instance_id: &str,
        job_id: &str,
        supervised: bool,
    ) -> WorkerResult<Self> {
        Self::open_with_share(bridge_dir, instance_id, job_id, supervised, DIRECTORY_SHARE)
    }

    #[cfg(any(test, feature = "test-support"))]
    pub(crate) fn open_allow_delete_for_tests(
        bridge_dir: &Path,
        instance_id: &str,
        job_id: &str,
    ) -> WorkerResult<Self> {
        Self::open_with_share(
            bridge_dir,
            instance_id,
            job_id,
            false,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        )
    }

    fn open_with_share(
        bridge_dir: &Path,
        instance_id: &str,
        job_id: &str,
        supervised: bool,
        share: Dword,
    ) -> WorkerResult<Self> {
        let bridge_dir = normalize_absolute(bridge_dir)?;
        let (ancestors, bridge) = open_bridge_chain(&bridge_dir, share)?;
        let create = !supervised;
        let instances = bridge.child("instances", create, share)?;
        let instance = instances.child(instance_id, create, share)?;
        let artifact_root = instance.child("artifact-workers-v1", create, share)?;
        let job = artifact_root.child(job_id, create, share)?;
        Ok(Self {
            _ancestors: ancestors,
            _bridge: bridge,
            instances,
            _instance: instance,
            _artifact_root: artifact_root,
            job,
            manifest_name: format!("{instance_id}.json"),
        })
    }

    pub(crate) fn current_job_dir(&self) -> WorkerResult<PathBuf> {
        final_path(self.job.handle())
    }

    pub(crate) fn read_job(&self, name: &str, limit: u64) -> WorkerResult<Option<Vec<u8>>> {
        let Some(file) = open_existing_relative(
            self.job.handle(),
            name,
            FILE_READ_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        )?
        else {
            return Ok(None);
        };
        read_handle(file, "A private worker file", limit).map(Some)
    }

    pub(crate) fn read_manifest(&self, limit: u64) -> WorkerResult<Option<Vec<u8>>> {
        if let Some(primary) = self.read_manifest_named(&self.manifest_name, limit)? {
            return Ok(Some(primary));
        }
        // The Windows Lua writer moves the previous heartbeat aside before
        // installing the new one. Recheck the primary after reading the backup
        // so a primary installed during that gap remains authoritative.
        let previous = self.read_manifest_named(&format!("{}.previous", self.manifest_name), limit);
        match self.read_manifest_named(&self.manifest_name, limit)? {
            Some(primary) => Ok(Some(primary)),
            None => previous,
        }
    }

    fn read_manifest_named(&self, name: &str, limit: u64) -> WorkerResult<Option<Vec<u8>>> {
        let Some(file) = open_existing_relative(
            self.instances.handle(),
            name,
            FILE_READ_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        )?
        else {
            return Ok(None);
        };
        read_handle(file, "The session registry entry", limit).map(Some)
    }

    pub(crate) fn file_exists(&self, name: &str) -> WorkerResult<bool> {
        let Some(file) = open_existing_relative(
            self.job.handle(),
            name,
            FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        )?
        else {
            return Ok(false);
        };
        verify_private_file(&file, "A private worker file")?;
        Ok(true)
    }

    pub(crate) fn metadata(&self, name: &str) -> WorkerResult<Metadata> {
        let Some(file) = open_existing_relative(
            self.job.handle(),
            name,
            FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        )?
        else {
            return Err(WorkerError::new(
                "corrupt",
                "Private worker staging disappeared.",
            ));
        };
        verify_private_file(&file, "Private worker staging")
    }

    pub(crate) fn remove(&self, name: &str) -> WorkerResult<()> {
        delete_relative(self.job.handle(), name)
    }

    pub(crate) fn open_input_new(&self) -> WorkerResult<File> {
        let file = nt_open(
            self.job.handle().as_raw_handle(),
            super::INPUT,
            FILE_READ_DATA
                | FILE_WRITE_DATA
                | FILE_APPEND_DATA
                | FILE_READ_ATTRIBUTES
                | READ_CONTROL
                | SYNCHRONIZE,
            0,
            FILE_CREATE,
            FILE_NON_DIRECTORY_FILE | FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT,
            FILE_ATTRIBUTE_NORMAL,
        )
        .map_err(|code| {
            if code == ERROR_ALREADY_EXISTS || code == ERROR_FILE_EXISTS {
                WorkerError::new(
                    "worker_unavailable",
                    "Private sample staging already exists.",
                )
            } else {
                worker_path("Private sample staging", code)
            }
        })?;
        verify_private_file(&file, "Private sample staging")?;
        Ok(file)
    }

    pub(crate) fn atomic_write(
        &self,
        lock: &JobLock,
        name: &str,
        bytes: &[u8],
    ) -> WorkerResult<()> {
        self.atomic_write_before_commit(lock, name, bytes, || {})
    }

    pub(crate) fn atomic_write_before_commit(
        &self,
        lock: &JobLock,
        name: &str,
        bytes: &[u8],
        before_commit: impl FnOnce(),
    ) -> WorkerResult<()> {
        if name.contains(['/', '\\', ':']) || name == "." || name == ".." {
            return Err(WorkerError::new(
                "invalid_request",
                "Invalid worker control name.",
            ));
        }
        let temporary = format!(".{name}.tmp");
        let mut file = nt_open(
            self.job.handle().as_raw_handle(),
            &temporary,
            FILE_READ_DATA
                | FILE_WRITE_DATA
                | FILE_APPEND_DATA
                | FILE_READ_ATTRIBUTES
                | FILE_WRITE_ATTRIBUTES
                | DELETE
                | READ_CONTROL
                | SYNCHRONIZE,
            0,
            FILE_CREATE,
            FILE_NON_DIRECTORY_FILE | FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT,
            FILE_ATTRIBUTE_NORMAL,
        )
        .map_err(|code| worker_path("A temporary worker control", code))?;
        verify_private_file(&file, "A temporary worker control")?;
        file.write_all(bytes)
            .map_err(|error| io_error("Could not write a temporary worker control", error))?;
        file.sync_all()
            .map_err(|error| io_error("Could not flush a temporary worker control", error))?;
        let is_progress = name == super::PROGRESS;
        let mut published_progress = lock.progress.borrow_mut();
        let previous = published_progress.as_ref().filter(|_| is_progress);
        let next_id = is_progress.then(|| file_id(&file)).transpose()?;

        // Keep the source handle open through rename. All ancestors of the
        // destination path are held without delete sharing in production.
        let destination = self.current_job_dir()?.join(name);
        before_commit();
        verify_unnamed_stream(&file, "A temporary worker control")?;
        // Only progress can be replaced, and only the file this same locked
        // run published. Keep the inspected handle through the native rename.
        let checked = previous
            .map(|previous| self.open_progress(&file_id(previous)?))
            .transpose()?;
        // Windows provides no rename conditioned on the target's ID. POSIX
        // replacement needs delete sharing. The job lock excludes other
        // protocol publishers. A process with write rights in the private job
        // directory can bypass the lock and change the name or its streams
        // between inspection and the rename.
        rename_handle(&file, &destination, checked.is_some())
            .map_err(|error| io_error("Could not publish a worker control", error))?;
        flush_directory(self.job.handle());
        drop(file);
        if let Some(id) = next_id {
            *published_progress = Some(self.open_progress(&id)?);
        }
        Ok(())
    }

    fn open_progress(&self, expected: &FileIdInfo) -> WorkerResult<File> {
        let progress = open_existing_relative(
            self.job.handle(),
            super::PROGRESS,
            FILE_READ_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
            FILE_SHARE_READ | FILE_SHARE_DELETE,
        )?;
        let Some(progress) = progress else {
            return Err(WorkerError::new(
                "path_denied",
                "Worker progress disappeared.",
            ));
        };
        if file_id(&progress)? != *expected {
            return Err(WorkerError::new(
                "path_denied",
                "Worker progress was substituted.",
            ));
        }
        verify_private_file(&progress, "Worker progress")?;
        Ok(progress)
    }

    pub(crate) fn acquire_lock(&self, inherited: Option<i32>) -> WorkerResult<JobLock> {
        if inherited.is_some() {
            return Err(WorkerError::new(
                "worker_unavailable",
                "An inherited POSIX lock descriptor is not valid on Windows.",
            ));
        }
        let file = nt_open(
            self.job.handle().as_raw_handle(),
            super::LOCK,
            FILE_READ_DATA | FILE_WRITE_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
            0,
            FILE_OPEN_IF,
            FILE_NON_DIRECTORY_FILE | FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT,
            FILE_ATTRIBUTE_NORMAL,
        )
        .map_err(|code| {
            if code == ERROR_SHARING_VIOLATION || code == ERROR_LOCK_VIOLATION {
                WorkerError::new("worker_unavailable", "Another worker owns this job.")
            } else {
                worker_path("The private worker lock", code)
            }
        })?;
        verify_private_file(&file, "The private worker lock")?;
        let mut overlapped: Overlapped = unsafe { std::mem::zeroed() };
        let locked = unsafe {
            LockFileEx(
                file.as_raw_handle(),
                LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
                0,
                1,
                0,
                &mut overlapped,
            )
        };
        if locked == 0 {
            let code = unsafe { GetLastError() };
            if code == ERROR_LOCK_VIOLATION || code == ERROR_SHARING_VIOLATION {
                return Err(WorkerError::new(
                    "worker_unavailable",
                    "Another worker owns this job.",
                ));
            }
            return Err(io_error(
                "Could not lock the private worker job",
                io::Error::from_raw_os_error(code as i32),
            ));
        }
        Ok(JobLock {
            progress: RefCell::new(None),
            _file: file,
        })
    }
}

/// Handle-owned exclusive per-job lock.  Closing it (or process death) releases
/// the kernel lock.
pub(crate) struct JobLock {
    progress: RefCell<Option<File>>,
    _file: File,
}

/// Atomic replace primitive.  It never deletes the destination: a failed
/// replacement leaves it intact.
/// Atomic replace primitive used by the worker tests.  It exercises the
/// no-delete fallback semantics but is not used for production publication.
#[cfg(any(test, feature = "test-support"))]
pub(crate) fn replace_file(source: &Path, destination: &Path) -> WorkerResult<()> {
    let source_name = wide(source.as_os_str());
    let destination_name = wide(destination.as_os_str());
    let result = unsafe {
        MoveFileExW(
            source_name.as_ptr(),
            destination_name.as_ptr(),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
    };
    if result == 0 {
        return Err(io_error(
            "Could not publish a worker control",
            io::Error::last_os_error(),
        ));
    }
    Ok(())
}

#[cfg(any(test, feature = "test-support"))]
pub(crate) fn secure_test_directory(path: &Path) -> io::Result<()> {
    let absolute = std::path::absolute(path)?;
    let file = open_absolute_directory(&absolute, true, DIRECTORY_SHARE)?;
    let metadata = file.metadata()?;
    if !metadata.is_dir() || metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(io::Error::from_raw_os_error(ERROR_ACCESS_DENIED as i32));
    }
    let (_, mut acl) = creation_acl(true)?;
    set_private_dacl(file.as_raw_handle(), &mut acl)?;
    verify_private_security(file.as_raw_handle(), true)
        .map_err(|error| io::Error::new(io::ErrorKind::PermissionDenied, error.message))
}

#[cfg(any(test, feature = "test-support"))]
pub(crate) fn add_test_callback_read_ace(path: &Path, current_user: bool) -> io::Result<()> {
    use std::fs::OpenOptions;
    use std::os::windows::fs::OpenOptionsExt;

    const WIN_WORLD_SID: Dword = 1;
    let mut sid = if current_user {
        current_user_sid()?
    } else {
        well_known_sid(WIN_WORLD_SID)?
    };
    let file = OpenOptions::new()
        .access_mode(WRITE_DAC | READ_CONTROL | FILE_READ_ATTRIBUTES)
        .open(path)
        .map_err(|error| io::Error::other(format!("open fixture: {error}")))?;
    let (_, mut acl) = creation_acl(false)?;
    let mut condition = wide(OsStr::new("(@User.Department == \"Finance\")"));
    let mut length = 0;
    let added = unsafe {
        AddConditionalAce(
            acl.as_mut_ptr().cast(),
            ACL_REVISION,
            0,
            ACCESS_ALLOWED_CALLBACK_ACE_TYPE,
            FILE_READ_DATA,
            sid.as_mut_ptr().cast(),
            condition.as_mut_ptr(),
            &mut length,
        )
    };
    if added == 0 {
        return Err(io::Error::other(format!(
            "add callback ACE: {}",
            io::Error::last_os_error()
        )));
    }
    set_private_dacl(file.as_raw_handle(), &mut acl)
        .map_err(|error| io::Error::other(format!("set fixture DACL: {error}")))
}
