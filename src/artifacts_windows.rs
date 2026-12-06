//! Windows backend for the private immutable artifact store.
//!
//! This module implements the same internal contract as the POSIX backend in
//! `artifacts.rs`.  It deliberately does not fall back to unverified path
//! operations:
//!
//! * every entry point opens its final component with
//!   `FILE_OPEN_REPARSE_POINT` and rejects reparse points, devices, hard links
//!   and alternate data streams;
//! * *every* child operation is relative to a held directory handle
//!   (`NtCreateFile` with `RootDirectory`, and `NtSetInformationFile` with
//!   `FileRenameInformation`), so renaming or replacing an ancestor path
//!   cannot redirect a read, create, rename or unlink outside that handle;
//!   directory enumeration and stream enumeration are also handle-based;
//! * directories and files are owned by the current user with a protected DACL
//!   granting only that user and SYSTEM;
//! * the per-instance metadata lock is a held `LockFileEx` byte-range lock, so
//!   two processes cannot publish at the same time;
//! * publication uses a same-directory rename and a ready manifest as the
//!   visibility point; the store never writes the payload again, and every
//!   later access revalidates volume/file identity, size, timestamps, ACL/ADS
//!   state and the committed digest through a handle that denies writers;
//! * deletion is performed through verified handles, never a caller-supplied
//!   path.
//!
//! Bootstrap opens only the volume root by absolute path. Every subsequent
//! path component and store operation is relative to an already-held handle.
//!
//! ## Deliberate fail-closed gaps
//!
//! Full POSIX artifact maintenance also reclaims request records, job
//! sidecars, raw job journals, worker directories, edit requests, native
//! script journals, callback observations and render residue after their
//! subsystem-specific proofs.  That logic is not duplicated here.  The
//! Windows backend therefore:
//!
//! * retires/removes artifacts, retention tombstones, the maintenance journal
//!   and fully settled (empty or artifact-only) dead instances;
//! * pins a dead instance whose non-artifact data directories are non-empty,
//!   instead of deleting jobs, requests, worker state or render residue from
//!   weaker generic evidence;
//! * never deletes unknown or contested entries, and reports them through
//!   `pending`, `pending_reasons` or `quarantined` rather than claiming they
//!   were reclaimed.
//!
//! These are documented limitations, not silent success.  Artifact-store
//! security and lifecycle (admission, quotas, leases, reads, staging,
//! retirement and tombstone cleanup) are implemented on Windows.

#![allow(dead_code)]

use super::*;

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::ffi::c_void;
use std::fs::{self, File as StdFile};
use std::io::{self, Write};
use std::os::windows::ffi::OsStrExt;
use std::os::windows::fs::{FileExt, MetadataExt};
use std::os::windows::io::{AsRawHandle, FromRawHandle, RawHandle};
use std::path::{Component, Path, PathBuf, Prefix};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};

type Handle = RawHandle;
type Dword = u32;
type Bool = i32;

const INVALID_HANDLE_VALUE: Handle = -1isize as Handle;

const GENERIC_READ: Dword = 0x8000_0000;
const GENERIC_WRITE: Dword = 0x4000_0000;
const DELETE: Dword = 0x0001_0000;
const READ_CONTROL: Dword = 0x0002_0000;
const SYNCHRONIZE: Dword = 0x0010_0000;
const FILE_LIST_DIRECTORY: Dword = 0x0000_0001;
const FILE_READ_ATTRIBUTES: Dword = 0x0000_0080;
const FILE_WRITE_ATTRIBUTES: Dword = 0x0000_0100;
const FILE_ALL_ACCESS: Dword = 0x001f_01ff;

const FILE_SHARE_READ: Dword = 0x0000_0001;
const FILE_SHARE_WRITE: Dword = 0x0000_0002;
const FILE_SHARE_DELETE: Dword = 0x0000_0004;
const SHARE_ALL: Dword = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE;

const OPEN_EXISTING: Dword = 3;

const FILE_OPEN: Dword = 1;
const FILE_CREATE: Dword = 2;
const FILE_DIRECTORY_FILE: Dword = 0x0000_0001;
const FILE_NON_DIRECTORY_FILE: Dword = 0x0000_0040;
const FILE_SYNCHRONOUS_IO_NONALERT: Dword = 0x0000_0020;
const FILE_OPEN_REPARSE_POINT: Dword = 0x0020_0000;
const OBJ_CASE_INSENSITIVE: Dword = 0x0000_0040;
const OBJ_DONT_REPARSE: Dword = 0x0000_1000;
const FILE_TRAVERSE: Dword = 0x0000_0020;
const FILE_DELETE_CHILD: Dword = 0x0000_0040;

const FILE_ATTRIBUTE_READONLY: Dword = 0x0000_0001;
const FILE_ATTRIBUTE_DIRECTORY: Dword = 0x0000_0010;
const FILE_ATTRIBUTE_DEVICE: Dword = 0x0000_0040;
const FILE_ATTRIBUTE_NORMAL: Dword = 0x0000_0080;
const FILE_ATTRIBUTE_REPARSE_POINT: Dword = 0x0000_0400;

const FILE_FLAG_BACKUP_SEMANTICS: Dword = 0x0200_0000;
const FILE_FLAG_OPEN_REPARSE_POINT: Dword = 0x0020_0000;

const LOCKFILE_FAIL_IMMEDIATELY: Dword = 0x0000_0001;
const LOCKFILE_EXCLUSIVE_LOCK: Dword = 0x0000_0002;

const SE_FILE_OBJECT: Dword = 1;
const OWNER_SECURITY_INFORMATION: Dword = 0x0000_0001;
const DACL_SECURITY_INFORMATION: Dword = 0x0000_0004;
const TOKEN_QUERY: Dword = 0x0008;
const TOKEN_USER_INFORMATION_CLASS: Dword = 1;
const ACL_REVISION: Dword = 2;
const ACL_SIZE_INFORMATION_CLASS: Dword = 2;
const ACCESS_ALLOWED_ACE_TYPE: u8 = 0;
const ACCESS_DENIED_ACE_TYPE: u8 = 1;
const OBJECT_INHERIT_ACE: u8 = 0x01;
const CONTAINER_INHERIT_ACE: u8 = 0x02;
const WIN_LOCAL_SYSTEM_SID: Dword = 22;
const FILE_BASIC_INFO_CLASS: u32 = 0;
const FILE_NAME_INFO_CLASS: u32 = 2;
const FILE_DISPOSITION_INFO_CLASS: u32 = 4;
const FILE_STREAM_INFO_CLASS: u32 = 7;
const FILE_ATTRIBUTE_TAG_INFO_CLASS: u32 = 9;
const FILE_ID_BOTH_DIRECTORY_INFO_CLASS: u32 = 10;
const FILE_ID_BOTH_DIRECTORY_RESTART_CLASS: u32 = 11;
const ERROR_NO_MORE_FILES: i32 = 18;
const ERROR_HANDLE_EOF: i32 = 38;
const ERROR_INVALID_FUNCTION: i32 = 1;
const ERROR_INVALID_PARAMETER: i32 = 87;
const ERROR_NOT_SUPPORTED: i32 = 50;
const ERROR_MORE_DATA: i32 = 234;
const ERROR_SHARING_VIOLATION: i32 = 32;
const ERROR_LOCK_VIOLATION: i32 = 33;
const ERROR_CANT_ACCESS_FILE: i32 = 1920;
const ERROR_REPARSE_POINT_ENCOUNTERED: i32 = 4395;

const DIR_MODE: u32 = 0;
const LOCK_NAME: &str = "instance.lock";
const CLOCK_NAME: &str = "clock.json";
const CLOCK_TEMP: &str = "clock.json.tmp";
const MAINTENANCE_NAME: &str = "artifact-maintenance-v1.json";
const MAINTENANCE_TEMP: &str = "artifact-maintenance-v1.json.tmp";
const MAINTENANCE_LEGACY: &str = "artifact-maintenance-v1.json.legacy";
const MAINTENANCE_LOCK: &str = "artifact-maintenance-v1.lock";
const INSTANCE_DIRECTORIES: [&str; 9] = [
    "jobs",
    "artifacts-v1",
    "artifact-workers-v1",
    "artifact-requests-v1",
    "retired-generations-v1",
    "edit-requests",
    "native-scripts",
    "callback-observations",
    "render-workers-v1",
];
const DEAD_TOMBSTONE_SUFFIX: &str = ".maintenance-dead.json";
const DEAD_TOMBSTONE_TEMP_SUFFIX: &str = ".maintenance-dead.json.tmp";
const INSTANCE_CONTROL_FILES: [&str; 4] = [
    MAINTENANCE_NAME,
    MAINTENANCE_TEMP,
    MAINTENANCE_LEGACY,
    MAINTENANCE_LOCK,
];
const ARTIFACT_ROOT_CONTROL_FILES: [&str; 3] = [LOCK_NAME, CLOCK_NAME, CLOCK_TEMP];
const RECORD_NAME: &str = "record.json";
const RECORD_TEMP: &str = "record.json.tmp";
const STAGED_NAME: &str = "staged.json";
const RESERVATION_NAME: &str = "reservation.json";
const PAYLOAD_NAME: &str = "payload";
const PAYLOAD_PART: &str = "payload.part";
const COMMIT_RESIDUE: [&str; 3] = [PAYLOAD_PART, STAGED_NAME, RESERVATION_NAME];
// render-copy-residue-v1: these two private control names are only accepted
// through the terminal-proof condition in verify_render_copy_residue.
const RENDER_COPY_ACTIVE: &str = ".render-copy-active";
const RENDER_COPY_SCRIPT: &str = ".render-copy.ps1";

#[repr(C)]
struct Overlapped {
    internal: usize,
    internal_high: usize,
    offset: Dword,
    offset_high: Dword,
    event: Handle,
}

#[repr(C)]
struct FileBasicInfo {
    creation_time: i64,
    last_access_time: i64,
    last_write_time: i64,
    change_time: i64,
    file_attributes: Dword,
}

#[repr(C)]
struct FileDispositionInfo {
    delete_file: u8,
}

#[repr(C)]
struct FileAttributeTagInfo {
    file_attributes: Dword,
    reparse_tag: Dword,
}

#[repr(C)]
struct SidAndAttributes {
    sid: *mut c_void,
    attributes: Dword,
}

#[repr(C)]
struct TokenUser {
    user: SidAndAttributes,
}

#[repr(C)]
struct AclSizeInformation {
    ace_count: Dword,
    acl_bytes_in_use: Dword,
    acl_bytes_free: Dword,
}

type NtStatus = i32;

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
    security_descriptor: *mut c_void,
    security_quality_of_service: *mut c_void,
}

#[repr(C)]
struct IoStatusBlock {
    status: NtStatus,
    information: usize,
}

#[repr(C)]
struct FileRenameInfo {
    replace_if_exists: Dword,
    root_directory: Handle,
    file_name_length: Dword,
    file_name: [u16; 1],
}

#[repr(C)]
struct FileStreamInfo {
    next_entry_offset: Dword,
    stream_name_length: Dword,
    stream_size: i64,
    stream_allocation_size: i64,
    stream_name: [u16; 1],
}

#[repr(C)]
struct FileIdBothDirectoryInfo {
    next_entry_offset: Dword,
    file_index: Dword,
    creation_time: i64,
    last_access_time: i64,
    last_write_time: i64,
    change_time: i64,
    end_of_file: i64,
    allocation_size: i64,
    file_attributes: Dword,
    file_name_length: Dword,
    ea_size: Dword,
    short_name_length: u8,
    short_name: [u16; 12],
    file_id: i64,
    file_name: [u16; 1],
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

#[link(name = "kernel32")]
unsafe extern "system" {
    fn CreateFileW(
        name: *const u16,
        access: Dword,
        share: Dword,
        attributes: *mut c_void,
        disposition: Dword,
        flags: Dword,
        template: Handle,
    ) -> Handle;
    fn GetFileInformationByHandle(file: Handle, info: *mut ByHandleFileInformation) -> Bool;
    fn GetFileInformationByHandleEx(
        file: Handle,
        class: u32,
        info: *mut c_void,
        size: Dword,
    ) -> Bool;
    fn SetFileInformationByHandle(file: Handle, class: u32, info: *mut c_void, size: Dword)
    -> Bool;
    fn LockFileEx(
        file: Handle,
        flags: Dword,
        reserved: Dword,
        low: Dword,
        high: Dword,
        overlapped: *mut Overlapped,
    ) -> Bool;
    fn UnlockFileEx(
        file: Handle,
        reserved: Dword,
        low: Dword,
        high: Dword,
        overlapped: *mut Overlapped,
    ) -> Bool;
    fn GetCurrentProcess() -> Handle;
    fn CloseHandle(handle: Handle) -> Bool;
    fn LocalFree(memory: *mut c_void) -> *mut c_void;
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
        ea_buffer: *mut c_void,
        ea_length: Dword,
    ) -> NtStatus;
    fn NtSetInformationFile(
        handle: Handle,
        io_status: *mut IoStatusBlock,
        info: *mut c_void,
        length: Dword,
        class: Dword,
    ) -> NtStatus;
    fn RtlNtStatusToDosError(status: NtStatus) -> Dword;
}

#[link(name = "advapi32")]
unsafe extern "system" {
    fn OpenProcessToken(process: Handle, access: Dword, token: *mut Handle) -> Bool;
    fn GetTokenInformation(
        token: Handle,
        class: Dword,
        info: *mut c_void,
        length: Dword,
        returned: *mut Dword,
    ) -> Bool;
    fn GetSecurityInfo(
        handle: Handle,
        object_type: Dword,
        info: Dword,
        owner: *mut *mut c_void,
        group: *mut *mut c_void,
        dacl: *mut *mut c_void,
        sacl: *mut *mut c_void,
        descriptor: *mut *mut c_void,
    ) -> Dword;
    fn InitializeSecurityDescriptor(descriptor: *mut SecurityDescriptor, revision: Dword) -> Bool;
    fn SetSecurityDescriptorOwner(
        descriptor: *mut SecurityDescriptor,
        owner: *mut c_void,
        defaulted: Bool,
    ) -> Bool;
    fn SetSecurityDescriptorDacl(
        descriptor: *mut SecurityDescriptor,
        present: Bool,
        acl: *mut c_void,
        defaulted: Bool,
    ) -> Bool;
    fn SetSecurityDescriptorControl(
        descriptor: *mut SecurityDescriptor,
        mask: u16,
        control: u16,
    ) -> Bool;
    fn InitializeAcl(acl: *mut c_void, size: Dword, revision: Dword) -> Bool;
    fn AddAccessAllowedAceEx(
        acl: *mut c_void,
        revision: Dword,
        flags: Dword,
        mask: Dword,
        sid: *mut c_void,
    ) -> Bool;
    fn GetAclInformation(acl: *mut c_void, info: *mut c_void, size: Dword, class: Dword) -> Bool;
    fn GetAce(acl: *mut c_void, index: Dword, ace: *mut *mut c_void) -> Bool;
    fn GetLengthSid(sid: *mut c_void) -> Dword;
    fn EqualSid(left: *mut c_void, right: *mut c_void) -> Bool;
    fn CreateWellKnownSid(
        kind: Dword,
        domain: *mut c_void,
        sid: *mut c_void,
        size: *mut Dword,
    ) -> Bool;
}

fn wide(path: &Path) -> Vec<u16> {
    path.as_os_str().encode_wide().chain(Some(0)).collect()
}

fn io_error() -> io::Error {
    io::Error::last_os_error()
}

fn map_io(error: io::Error) -> ArtifactError {
    if matches!(
        error.raw_os_error(),
        Some(ERROR_SHARING_VIOLATION | ERROR_LOCK_VIOLATION)
    ) {
        return ArtifactError::new("unavailable", "A private artifact entry is busy.").retryable();
    }
    match error.kind() {
        io::ErrorKind::PermissionDenied
        | io::ErrorKind::AlreadyExists
        | io::ErrorKind::InvalidInput => ArtifactError::denied(),
        _ => ArtifactError::io(),
    }
}

fn handle_io_error() -> io::Error {
    io_error()
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct FileId {
    volume: u64,
    index: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct FileStamp {
    id: FileId,
    size: u64,
    created: u64,
    modified: u64,
    attributes: Dword,
}

struct File {
    file: StdFile,
    id: FileId,
}

impl File {
    fn metadata(&self) -> io::Result<fs::Metadata> {
        self.file.metadata()
    }

    fn try_clone(&self) -> io::Result<Self> {
        Ok(Self {
            file: self.file.try_clone()?,
            id: self.id,
        })
    }

    fn into_std(self) -> StdFile {
        self.file
    }

    fn stamp(&self) -> Result<FileStamp, ArtifactError> {
        file_stamp(&self.file, self.id).map_err(map_io)
    }

    fn read_exact_at(&self, mut buffer: &mut [u8], mut offset: u64) -> io::Result<()> {
        while !buffer.is_empty() {
            let read = self.file.seek_read(buffer, offset)?;
            if read == 0 {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "artifact payload ended early",
                ));
            }
            offset += read as u64;
            buffer = &mut buffer[read..];
        }
        Ok(())
    }

    fn sync_all(&self) -> io::Result<()> {
        self.file.sync_all()
    }
}

fn raw_file(handle: Handle) -> io::Result<StdFile> {
    if handle == INVALID_HANDLE_VALUE || handle.is_null() {
        return Err(io_error());
    }
    Ok(unsafe { StdFile::from_raw_handle(handle) })
}

fn handle_info(handle: Handle) -> io::Result<ByHandleFileInformation> {
    let mut info = ByHandleFileInformation {
        file_attributes: 0,
        creation_time_low: 0,
        creation_time_high: 0,
        last_access_time_low: 0,
        last_access_time_high: 0,
        last_write_time_low: 0,
        last_write_time_high: 0,
        volume_serial_number: 0,
        file_size_high: 0,
        file_size_low: 0,
        number_of_links: 0,
        file_index_high: 0,
        file_index_low: 0,
    };
    if unsafe { GetFileInformationByHandle(handle, &mut info) } == 0 {
        return Err(io_error());
    }
    Ok(info)
}

fn file_id(handle: Handle) -> io::Result<FileId> {
    let info = handle_info(handle)?;
    Ok(FileId {
        volume: u64::from(info.volume_serial_number),
        index: (u64::from(info.file_index_high) << 32) | u64::from(info.file_index_low),
    })
}

fn link_count(handle: Handle) -> io::Result<u32> {
    Ok(handle_info(handle)?.number_of_links)
}

fn basic_info(handle: Handle) -> io::Result<FileBasicInfo> {
    let mut info = FileBasicInfo {
        creation_time: 0,
        last_access_time: 0,
        last_write_time: 0,
        change_time: 0,
        file_attributes: 0,
    };
    let status = unsafe {
        GetFileInformationByHandleEx(
            handle,
            FILE_BASIC_INFO_CLASS,
            (&mut info as *mut FileBasicInfo).cast(),
            std::mem::size_of::<FileBasicInfo>() as Dword,
        )
    };
    if status == 0 {
        return Err(io_error());
    }
    Ok(info)
}

fn file_stamp(file: &StdFile, id: FileId) -> io::Result<FileStamp> {
    // Used to bind directory entries to inspections. A metadata stamp
    // cannot authenticate bytes; payload verification always hashes them.
    let metadata = file.metadata()?;
    Ok(FileStamp {
        id,
        size: metadata.file_size(),
        created: metadata.creation_time(),
        modified: metadata.last_write_time(),
        attributes: metadata.file_attributes(),
    })
}

fn is_directory_stamp(stamp: &FileStamp) -> bool {
    stamp.attributes & FILE_ATTRIBUTE_DIRECTORY != 0
}

fn is_regular_stamp(stamp: &FileStamp) -> bool {
    stamp.attributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_DEVICE) == 0
        && stamp.attributes & FILE_ATTRIBUTE_REPARSE_POINT == 0
}

fn simple_name(name: &str) -> bool {
    if name.is_empty()
        || name == "."
        || name == ".."
        || name.ends_with('.')
        || name.ends_with(' ')
        || name
            .bytes()
            .any(|byte| byte < 0x20 || matches!(byte, b'/' | b'\\' | b':'))
    {
        return false;
    }
    let stem = name
        .split_once('.')
        .map_or(name, |(stem, _)| stem)
        .trim_end_matches(['.', ' '])
        .to_ascii_uppercase();
    if matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
        || (stem.len() == 4
            && (stem.starts_with("COM") || stem.starts_with("LPT"))
            && stem.as_bytes()[3].is_ascii_digit()
            && stem.as_bytes()[3] != b'0')
    {
        return false;
    }
    true
}

fn reject_attribute_tag(handle: Handle) -> io::Result<Dword> {
    let mut info = FileAttributeTagInfo {
        file_attributes: 0,
        reparse_tag: 0,
    };
    let status = unsafe {
        GetFileInformationByHandleEx(
            handle,
            FILE_ATTRIBUTE_TAG_INFO_CLASS,
            (&mut info as *mut FileAttributeTagInfo).cast(),
            std::mem::size_of::<FileAttributeTagInfo>() as Dword,
        )
    };
    if status == 0 {
        return Err(io_error());
    }
    if info.file_attributes & FILE_ATTRIBUTE_REPARSE_POINT != 0 || info.reparse_tag != 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "reparse point is not accepted",
        ));
    }
    if info.file_attributes & FILE_ATTRIBUTE_DEVICE != 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "device entries are not accepted",
        ));
    }
    Ok(info.file_attributes)
}

fn create_raw(
    path: &Path,
    access: Dword,
    share: Dword,
    disposition: Dword,
    attributes: Dword,
) -> io::Result<StdFile> {
    let name = wide(path);
    let handle = unsafe {
        CreateFileW(
            name.as_ptr(),
            access,
            share,
            std::ptr::null_mut(),
            disposition,
            attributes,
            std::ptr::null_mut(),
        )
    };
    raw_file(handle)
}

fn nt_error(status: NtStatus) -> io::Error {
    let code = unsafe { RtlNtStatusToDosError(status) };
    if matches!(
        code as i32,
        ERROR_CANT_ACCESS_FILE | ERROR_REPARSE_POINT_ENCOUNTERED
    ) {
        io::Error::new(
            io::ErrorKind::PermissionDenied,
            "reparse point is not accepted",
        )
    } else {
        io::Error::from_raw_os_error(code as i32)
    }
}

#[repr(C)]
struct SecurityDescriptor {
    revision: u8,
    reserved: u8,
    control: u16,
    owner: *mut c_void,
    group: *mut c_void,
    sacl: *mut c_void,
    dacl: *mut c_void,
}

fn nt_open_at(
    parent: &File,
    name: &str,
    access: Dword,
    disposition: Dword,
    options: Dword,
    file_attributes: Dword,
) -> io::Result<StdFile> {
    nt_open_at_with(
        parent,
        name,
        access,
        disposition,
        options,
        file_attributes,
        SHARE_ALL,
        None,
    )
}

#[allow(clippy::too_many_arguments)]
fn nt_open_at_with(
    parent: &File,
    name: &str,
    access: Dword,
    disposition: Dword,
    options: Dword,
    file_attributes: Dword,
    share: Dword,
    security: Option<&mut SecurityDescriptor>,
) -> io::Result<StdFile> {
    if !simple_name(name) {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "invalid private child name",
        ));
    }
    let mut wide_name: Vec<u16> = name.encode_utf16().collect();
    let length = u16::try_from(wide_name.len() * std::mem::size_of::<u16>())
        .map_err(|_| io::Error::from(io::ErrorKind::InvalidInput))?;
    let mut unicode = UnicodeString {
        length,
        maximum_length: length,
        buffer: wide_name.as_mut_ptr(),
    };
    let mut attributes = ObjectAttributes {
        length: std::mem::size_of::<ObjectAttributes>() as Dword,
        root_directory: parent.file.as_raw_handle(),
        object_name: &mut unicode,
        attributes: OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE,
        security_descriptor: security.map_or(std::ptr::null_mut(), |descriptor| {
            std::ptr::from_mut(descriptor).cast()
        }),
        security_quality_of_service: std::ptr::null_mut(),
    };
    let mut io_status = IoStatusBlock {
        status: 0,
        information: 0,
    };
    let mut handle: Handle = std::ptr::null_mut();
    let status = unsafe {
        NtCreateFile(
            &mut handle,
            access,
            &mut attributes,
            &mut io_status,
            std::ptr::null_mut(),
            file_attributes,
            share,
            disposition,
            options | FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT,
            std::ptr::null_mut(),
            0,
        )
    };
    if status < 0 {
        return Err(nt_error(status));
    }
    raw_file(handle)
}

const DIRECTORY_READ: Dword =
    FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE;
const DIRECTORY_WRITE: Dword = DIRECTORY_READ | GENERIC_WRITE | FILE_DELETE_CHILD;
const DIRECTORY_WALK: Dword = FILE_TRAVERSE | FILE_READ_ATTRIBUTES | SYNCHRONIZE;

fn directory_from_handle(file: StdFile) -> io::Result<File> {
    let attributes = reject_attribute_tag(file.as_raw_handle())?;
    if attributes & FILE_ATTRIBUTE_DIRECTORY == 0 || attributes & FILE_ATTRIBUTE_DEVICE != 0 {
        return Err(io::Error::new(
            io::ErrorKind::NotADirectory,
            "expected a directory",
        ));
    }
    Ok(File {
        id: file_id(file.as_raw_handle())?,
        file,
    })
}

fn check_volume_root(directory: &File) -> io::Result<()> {
    // FILE_NAME_INFO reports the name relative to the volume (or share).
    // A drive alias to an ordinary directory is not a bootstrap root.
    let mut name_info = [0u32; 2];
    let status = unsafe {
        GetFileInformationByHandleEx(
            directory.file.as_raw_handle(),
            FILE_NAME_INFO_CLASS,
            name_info.as_mut_ptr().cast(),
            std::mem::size_of_val(&name_info) as Dword,
        )
    };
    if status == 0 || name_info[0] != 2 || name_info[1] as u16 != b'\\' as u16 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "artifact bootstrap must start at a volume or share root",
        ));
    }
    Ok(())
}

fn create_directory_at(parent: &File, name: &str, access: Dword) -> io::Result<StdFile> {
    with_private_security(true, |security| {
        nt_open_at_with(
            parent,
            name,
            access,
            FILE_CREATE,
            FILE_DIRECTORY_FILE,
            FILE_ATTRIBUTE_DIRECTORY,
            SHARE_ALL,
            Some(security),
        )
    })
}

fn walk_directory(path: &Path, create: bool, access: Dword) -> io::Result<File> {
    let path = std::path::absolute(path)?;
    let mut components = path.components().peekable();
    let Some(Component::Prefix(prefix)) = components.next() else {
        return Err(io::Error::from(io::ErrorKind::PermissionDenied));
    };
    // Device namespaces and verbatim non-filesystem paths are not volumes.
    if !matches!(
        prefix.kind(),
        Prefix::Disk(_) | Prefix::VerbatimDisk(_) | Prefix::UNC(_, _) | Prefix::VerbatimUNC(_, _)
    ) || components.next() != Some(Component::RootDir)
        || components.peek().is_none()
    {
        return Err(io::Error::from(io::ErrorKind::PermissionDenied));
    }
    let mut volume = prefix.as_os_str().to_os_string();
    volume.push("\\");
    let volume = PathBuf::from(volume);
    let raw = create_raw(
        &volume,
        DIRECTORY_WALK,
        SHARE_ALL,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
    )?;
    let mut directory = directory_from_handle(raw)?;
    check_volume_root(&directory)?;
    let mut creating_suffix = false;
    while let Some(component) = components.next() {
        let Component::Normal(name) = component else {
            return Err(io::Error::from(io::ErrorKind::PermissionDenied));
        };
        let name = name
            .to_str()
            .ok_or_else(|| io::Error::from(io::ErrorKind::PermissionDenied))?;
        let mut access = if components.peek().is_none() {
            access
        } else {
            DIRECTORY_WALK
        };
        if creating_suffix {
            access |= READ_CONTROL;
        }
        let open = |access| nt_open_at(&directory, name, access, FILE_OPEN, FILE_DIRECTORY_FILE, 0);
        let raw = match open(access) {
            Err(error) if create && error.kind() == io::ErrorKind::NotFound => {
                creating_suffix = true;
                access |= READ_CONTROL;
                match create_directory_at(&directory, name, access) {
                    Err(error) if error.kind() == io::ErrorKind::AlreadyExists => open(access)?,
                    result => result?,
                }
            }
            result => result?,
        };
        directory = directory_from_handle(raw)?;
        // A concurrent creator may populate part of the missing suffix.
        // Verify its directories before descending into them.
        if creating_suffix {
            verify_private_acl(directory.file.as_raw_handle())?;
        }
    }
    Ok(directory)
}

fn open_child_at(
    parent: &File,
    name: &str,
    create: bool,
    private: bool,
) -> Result<File, io::Error> {
    let open = || {
        nt_open_at(
            parent,
            name,
            DIRECTORY_WRITE,
            FILE_OPEN,
            FILE_DIRECTORY_FILE,
            0,
        )
        .and_then(|raw| checked_child_directory(raw, private))
    };
    match open() {
        Err(error) if create && error.kind() == io::ErrorKind::NotFound => {
            match create_child_directory_new(parent, name, private) {
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => open(),
                result => result,
            }
        }
        result => result,
    }
}

fn checked_child_directory(raw: StdFile, private: bool) -> io::Result<File> {
    let directory = directory_from_handle(raw)?;
    if private {
        verify_private_acl(directory.file.as_raw_handle())?;
    } else {
        verify_owner(directory.file.as_raw_handle())?;
    }
    Ok(directory)
}

fn create_child_directory_new(parent: &File, name: &str, private: bool) -> Result<File, io::Error> {
    let raw = create_directory_at(parent, name, DIRECTORY_WRITE)?;
    checked_child_directory(raw, private)
}

fn open_existing_child_directory(parent: &File, name: &str, private: bool) -> io::Result<File> {
    open_child_at(parent, name, false, private)
}

fn open_child_directory(parent: &File, name: &str, private: bool) -> io::Result<File> {
    open_child_at(parent, name, true, private)
}

fn open_or_create_bridge(path: &Path) -> Result<File, ArtifactError> {
    let file = walk_directory(path, true, DIRECTORY_WRITE).map_err(map_io)?;
    verify_owner(file.file.as_raw_handle()).map_err(map_io)?;
    Ok(file)
}

fn current_user_sid() -> io::Result<Vec<u8>> {
    let mut token: Handle = std::ptr::null_mut();
    if unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) } == 0 {
        return Err(io_error());
    }
    let result = (|| {
        let mut length = 0u32;
        unsafe {
            GetTokenInformation(
                token,
                TOKEN_USER_INFORMATION_CLASS,
                std::ptr::null_mut(),
                0,
                &mut length,
            );
        }
        if length == 0 {
            return Err(io_error());
        }
        let mut storage = vec![0u64; (length as usize).div_ceil(8)];
        let buffer = storage.as_mut_ptr().cast::<u8>();
        if unsafe {
            GetTokenInformation(
                token,
                TOKEN_USER_INFORMATION_CLASS,
                buffer.cast(),
                length,
                &mut length,
            )
        } == 0
        {
            return Err(io_error());
        }
        let user = unsafe { &*buffer.cast::<TokenUser>() };
        let sid_length = unsafe { GetLengthSid(user.user.sid) } as usize;
        if sid_length == 0 {
            return Err(io_error());
        }
        Ok(unsafe { std::slice::from_raw_parts(user.user.sid.cast::<u8>(), sid_length) }.to_vec())
    })();
    unsafe {
        CloseHandle(token);
    }
    result
}

fn system_sid() -> io::Result<Vec<u8>> {
    let mut storage = [0u64; 9];
    let buffer = storage.as_mut_ptr().cast::<u8>();
    let mut length = (storage.len() * 8) as Dword;
    if unsafe {
        CreateWellKnownSid(
            WIN_LOCAL_SYSTEM_SID,
            std::ptr::null_mut(),
            buffer.cast(),
            &mut length,
        )
    } == 0
    {
        return Err(io_error());
    }
    Ok(unsafe { std::slice::from_raw_parts(buffer, length as usize) }.to_vec())
}

fn verify_owner(handle: Handle) -> io::Result<()> {
    let user = current_user_sid()?;
    let mut owner: *mut c_void = std::ptr::null_mut();
    let mut group: *mut c_void = std::ptr::null_mut();
    let mut dacl: *mut c_void = std::ptr::null_mut();
    let mut sacl: *mut c_void = std::ptr::null_mut();
    let mut descriptor: *mut c_void = std::ptr::null_mut();
    let status = unsafe {
        GetSecurityInfo(
            handle,
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION,
            &mut owner,
            &mut group,
            &mut dacl,
            &mut sacl,
            &mut descriptor,
        )
    };
    let result = if status != 0 {
        Err(io::Error::from_raw_os_error(status as i32))
    } else if owner.is_null() {
        Err(io::Error::from(io::ErrorKind::PermissionDenied))
    } else if unsafe { EqualSid(owner, user.as_ptr().cast_mut().cast()) } == 0 {
        Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "file is not owned by the current user",
        ))
    } else {
        Ok(())
    };
    if !descriptor.is_null() {
        unsafe {
            LocalFree(descriptor);
        }
    }
    result
}

fn with_private_security<T>(
    directory: bool,
    create: impl FnOnce(&mut SecurityDescriptor) -> io::Result<T>,
) -> io::Result<T> {
    let user = current_user_sid()?;
    let system = system_sid()?;
    let size = 8 + (8 + user.len()) + (8 + system.len()) + 32;
    let words = size.div_ceil(8);
    let mut storage = vec![0u64; words];
    let acl = storage.as_mut_ptr().cast::<c_void>();
    if unsafe { InitializeAcl(acl, size as Dword, ACL_REVISION) } == 0 {
        return Err(io_error());
    }
    let flags = if directory {
        Dword::from(OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE)
    } else {
        0
    };
    if unsafe {
        AddAccessAllowedAceEx(
            acl,
            ACL_REVISION,
            flags,
            FILE_ALL_ACCESS,
            user.as_ptr().cast_mut().cast(),
        )
    } == 0
    {
        return Err(io_error());
    }
    if unsafe {
        AddAccessAllowedAceEx(
            acl,
            ACL_REVISION,
            flags,
            FILE_ALL_ACCESS,
            system.as_ptr().cast_mut().cast(),
        )
    } == 0
    {
        return Err(io_error());
    }
    const SE_DACL_PROTECTED: u16 = 0x1000;
    let mut descriptor: SecurityDescriptor = unsafe { std::mem::zeroed() };
    if unsafe {
        InitializeSecurityDescriptor(&mut descriptor, 1) == 0
            || SetSecurityDescriptorOwner(&mut descriptor, user.as_ptr().cast_mut().cast(), 0) == 0
            || SetSecurityDescriptorDacl(&mut descriptor, 1, acl, 0) == 0
            || SetSecurityDescriptorControl(&mut descriptor, SE_DACL_PROTECTED, SE_DACL_PROTECTED)
                == 0
    } {
        return Err(io_error());
    }
    create(&mut descriptor)
}

fn verify_private_acl(handle: Handle) -> io::Result<()> {
    let user = current_user_sid()?;
    let system = system_sid()?;
    let mut owner: *mut c_void = std::ptr::null_mut();
    let mut group: *mut c_void = std::ptr::null_mut();
    let mut dacl: *mut c_void = std::ptr::null_mut();
    let mut sacl: *mut c_void = std::ptr::null_mut();
    let mut descriptor: *mut c_void = std::ptr::null_mut();
    let status = unsafe {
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
    let result = (|| {
        if status != 0 || descriptor.is_null() || owner.is_null() || dacl.is_null() {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "private ACL is missing",
            ));
        }
        if unsafe { EqualSid(owner, user.as_ptr().cast_mut().cast()) } == 0 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "private file owner is not the current user",
            ));
        }
        let mut info = AclSizeInformation {
            ace_count: 0,
            acl_bytes_in_use: 0,
            acl_bytes_free: 0,
        };
        if unsafe {
            GetAclInformation(
                dacl,
                (&mut info as *mut AclSizeInformation).cast(),
                std::mem::size_of::<AclSizeInformation>() as Dword,
                ACL_SIZE_INFORMATION_CLASS,
            )
        } == 0
        {
            return Err(io_error());
        }
        for index in 0..info.ace_count {
            let mut ace: *mut c_void = std::ptr::null_mut();
            if unsafe { GetAce(dacl, index, &mut ace) } == 0 {
                return Err(io_error());
            }
            if ace.is_null() {
                return Err(io::Error::new(io::ErrorKind::PermissionDenied, "null ACE"));
            }
            let ace_type = unsafe { *ace.cast::<u8>() };
            if ace_type == ACCESS_DENIED_ACE_TYPE {
                continue;
            }
            // Only basic grant ACEs have a SID at a fixed offset. Reject
            // object, compound, callback and unknown ACE forms fail-closed.
            if ace_type != ACCESS_ALLOWED_ACE_TYPE {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "private ACL contains an unsupported ACE",
                ));
            }
            let ace_size = unsafe { *ace.cast::<u16>().add(1) } as usize;
            if ace_size < 16 {
                return Err(io::Error::from(io::ErrorKind::PermissionDenied));
            }
            let sub_authorities = unsafe { *ace.cast::<u8>().add(9) } as usize;
            if 16 + sub_authorities * 4 != ace_size {
                return Err(io::Error::from(io::ErrorKind::PermissionDenied));
            }
            // Restrictive inheritance from a producer directory is legitimate.
            let sid = unsafe { ace.cast::<u8>().add(8) }.cast::<c_void>();
            if unsafe { EqualSid(sid, user.as_ptr().cast_mut().cast()) } == 0
                && unsafe { EqualSid(sid, system.as_ptr().cast_mut().cast()) } == 0
            {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "private ACL grants another principal",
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
    result
}

fn no_alternate_streams(file: &File) -> io::Result<()> {
    let handle = file.file.as_raw_handle();
    let name_offset = std::mem::offset_of!(FileStreamInfo, stream_name);
    let mut requested = 64 * 1024usize;
    loop {
        let mut storage = vec![0u64; requested.div_ceil(8)];
        let size = (storage.len() * std::mem::size_of::<u64>()) as Dword;
        let status = unsafe {
            GetFileInformationByHandleEx(
                handle,
                FILE_STREAM_INFO_CLASS,
                storage.as_mut_ptr().cast(),
                size,
            )
        };
        if status == 0 {
            let error = io_error();
            match error.raw_os_error() {
                Some(ERROR_HANDLE_EOF | ERROR_NO_MORE_FILES) => return Ok(()),
                Some(ERROR_INVALID_FUNCTION | ERROR_INVALID_PARAMETER | ERROR_NOT_SUPPORTED) => {
                    // The filesystem has no alternate-stream namespace.
                    return Ok(());
                }
                Some(ERROR_MORE_DATA) if requested < 16 * 1024 * 1024 => {
                    requested *= 2;
                    continue;
                }
                _ => return Err(error),
            }
        }
        let base = storage.as_ptr().cast::<u8>();
        let total = size as usize;
        let mut offset = 0usize;
        loop {
            if offset
                .checked_add(name_offset)
                .is_none_or(|end| end > total)
            {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "invalid stream entry extent",
                ));
            }
            let entry_start = offset;
            let entry = unsafe { &*base.add(offset).cast::<FileStreamInfo>() };
            let name_length = entry.stream_name_length as usize;
            if name_length % 2 != 0 {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "invalid stream name length",
                ));
            }
            if offset
                .checked_add(name_offset)
                .and_then(|value| value.checked_add(name_length))
                .is_none_or(|end| end > total)
            {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "invalid stream name extent",
                ));
            }
            let utf16 = unsafe {
                std::slice::from_raw_parts(
                    base.add(offset + name_offset).cast::<u16>(),
                    name_length / 2,
                )
            };
            let stream = String::from_utf16_lossy(utf16);
            if !stream.eq_ignore_ascii_case("::$DATA") {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "alternate data streams are not accepted",
                ));
            }
            let next = entry.next_entry_offset as usize;
            if next == 0 {
                return Ok(());
            }
            if next < name_offset {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "invalid stream entry offset",
                ));
            }
            offset = entry_start.checked_add(next).ok_or_else(|| {
                io::Error::new(io::ErrorKind::InvalidData, "invalid stream entry offset")
            })?;
        }
    }
}

fn set_readonly(file: &StdFile, readonly: bool) -> io::Result<()> {
    let mut info = basic_info(file.as_raw_handle())?;
    if readonly {
        info.file_attributes |= FILE_ATTRIBUTE_READONLY;
    } else {
        info.file_attributes &= !FILE_ATTRIBUTE_READONLY;
    }
    let status = unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle(),
            FILE_BASIC_INFO_CLASS,
            (&mut info as *mut FileBasicInfo).cast(),
            std::mem::size_of::<FileBasicInfo>() as Dword,
        )
    };
    if status == 0 { Err(io_error()) } else { Ok(()) }
}

fn verify_private_file(file: &File, single_link: bool) -> io::Result<()> {
    let metadata = file.metadata()?;
    if !metadata.is_file()
        || metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
        || metadata.file_attributes() & FILE_ATTRIBUTE_DEVICE != 0
        || (single_link && link_count(file.file.as_raw_handle())? != 1)
    {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "file is not a private single-link regular file",
        ));
    }
    verify_owner(file.file.as_raw_handle())?;
    verify_private_acl(file.file.as_raw_handle())?;
    no_alternate_streams(file)?;
    Ok(())
}

fn file_from_handle(file: StdFile, private: bool, expected_size: Option<u64>) -> io::Result<File> {
    let attributes = reject_attribute_tag(file.as_raw_handle())?;
    if attributes & FILE_ATTRIBUTE_DIRECTORY != 0 || attributes & FILE_ATTRIBUTE_DEVICE != 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "expected a regular file",
        ));
    }
    let metadata = file.metadata()?;
    if let Some(expected) = expected_size
        && metadata.file_size() != expected
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "file size does not match its descriptor",
        ));
    }
    let id = file_id(file.as_raw_handle())?;
    let verified = File { file, id };
    if private {
        verify_private_file(&verified, true)?;
    }
    Ok(verified)
}

fn open_regular_file(
    directory: &File,
    name: &str,
    expected_size: Option<u64>,
    private: bool,
) -> io::Result<File> {
    let file = nt_open_at(
        directory,
        name,
        GENERIC_READ | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
        FILE_OPEN,
        FILE_NON_DIRECTORY_FILE,
        0,
    )?;
    file_from_handle(file, private, expected_size)
}

fn open_stable_file(
    directory: &File,
    name: &str,
    expected_size: Option<u64>,
    writable: bool,
) -> io::Result<File> {
    let access = GENERIC_READ | READ_CONTROL | SYNCHRONIZE;
    let file = nt_open_at_with(
        directory,
        name,
        if writable {
            access | GENERIC_WRITE
        } else {
            access
        },
        FILE_OPEN,
        FILE_NON_DIRECTORY_FILE,
        0,
        FILE_SHARE_READ,
        None,
    )?;
    file_from_handle(file, true, expected_size)
}

fn payload_error(error: io::Error) -> ArtifactError {
    if error.raw_os_error() == Some(ERROR_SHARING_VIOLATION) {
        return ArtifactError::new(
            "unavailable",
            "The private artifact payload has an open writer.",
        )
        .retryable();
    }
    match error.kind() {
        io::ErrorKind::NotFound => ArtifactError::corrupt("Private artifact payload is missing."),
        io::ErrorKind::PermissionDenied => ArtifactError::denied(),
        io::ErrorKind::InvalidData | io::ErrorKind::IsADirectory => {
            ArtifactError::corrupt("Private artifact payload has invalid type or size.")
        }
        _ => map_io(error),
    }
}

fn create_private_file_with_share(
    directory: &File,
    name: &str,
    share: Dword,
) -> io::Result<StdFile> {
    let file = with_private_security(false, |security| {
        nt_open_at_with(
            directory,
            name,
            GENERIC_READ | GENERIC_WRITE | DELETE | READ_CONTROL | SYNCHRONIZE,
            FILE_CREATE,
            FILE_NON_DIRECTORY_FILE,
            FILE_ATTRIBUTE_NORMAL,
            share,
            Some(security),
        )
    })?;
    Ok(file_from_handle(file, true, None)?.into_std())
}

fn create_private_file(directory: &File, name: &str) -> Result<StdFile, ArtifactError> {
    create_private_file_with_share(directory, name, FILE_SHARE_READ).map_err(map_io)
}

fn open_lock_file(root: &File) -> Result<StdFile, ArtifactError> {
    open_or_create_lock_file(root, LOCK_NAME)
}

fn open_or_create_lock_file(directory: &File, name: &str) -> Result<StdFile, ArtifactError> {
    let open = || open_regular_file(directory, name, None, true).map(File::into_std);
    let file = match open() {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            match create_private_file_with_share(directory, name, SHARE_ALL) {
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                    open().map_err(map_io)?
                }
                result => result.map_err(map_io)?,
            }
        }
        Err(error) => return Err(map_io(error)),
    };
    if file.metadata().map_err(map_io)?.file_size() > 4096 {
        return Err(ArtifactError::corrupt(
            "Private lock file is unexpectedly large.",
        ));
    }
    Ok(file)
}

fn stat_at(directory: &File, name: &str) -> io::Result<FileStamp> {
    let file = nt_open_at(
        directory,
        name,
        FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
        FILE_OPEN,
        0,
        0,
    )?;
    let attributes = reject_attribute_tag(file.as_raw_handle())?;
    let id = file_id(file.as_raw_handle())?;
    let mut stamp = file_stamp(&file, id)?;
    stamp.attributes = attributes;
    Ok(stamp)
}

fn stat_at_optional(directory: &File, name: &[u8]) -> Result<Option<FileStamp>, ArtifactError> {
    let name = std::str::from_utf8(name).map_err(|_| ArtifactError::denied())?;
    if !simple_name(name) {
        return Err(ArtifactError::denied());
    }
    match stat_at(directory, name) {
        Ok(stamp) => Ok(Some(stamp)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(map_io(error)),
    }
}

fn list_directory(directory: &File) -> Result<Vec<Vec<u8>>, ArtifactError> {
    let before = directory.stamp()?;
    let mut names = Vec::new();
    let handle = directory.file.as_raw_handle();
    let mut class = FILE_ID_BOTH_DIRECTORY_RESTART_CLASS;
    let name_offset = std::mem::offset_of!(FileIdBothDirectoryInfo, file_name);
    let mut batches = 0usize;
    loop {
        batches += 1;
        if batches > 65_536 {
            return Err(ArtifactError::corrupt(
                "Private directory enumeration did not terminate.",
            ));
        }
        let mut storage = vec![0u64; 8192]; // 64 KiB, pointer-aligned
        let status = unsafe {
            GetFileInformationByHandleEx(
                handle,
                class,
                storage.as_mut_ptr().cast(),
                (storage.len() * std::mem::size_of::<u64>()) as Dword,
            )
        };
        if status == 0 {
            let error = io_error();
            if error.raw_os_error() == Some(ERROR_NO_MORE_FILES) {
                break;
            }
            return Err(map_io(error));
        }
        class = FILE_ID_BOTH_DIRECTORY_INFO_CLASS;
        let base = storage.as_ptr().cast::<u8>();
        let total = storage.len() * std::mem::size_of::<u64>();
        let mut offset = 0usize;
        loop {
            if offset
                .checked_add(std::mem::size_of::<FileIdBothDirectoryInfo>())
                .is_none_or(|end| end > total)
            {
                return Err(ArtifactError::corrupt(
                    "Private directory entry has an invalid extent.",
                ));
            }
            let entry = unsafe { &*base.add(offset).cast::<FileIdBothDirectoryInfo>() };
            let name_length = entry.file_name_length as usize;
            if name_length % 2 != 0
                || offset
                    .checked_add(name_offset)
                    .and_then(|value| value.checked_add(name_length))
                    .is_none_or(|end| end > total)
            {
                return Err(ArtifactError::corrupt(
                    "Private directory entry has an invalid name length.",
                ));
            }
            if name_length > 0 {
                let utf16 = unsafe {
                    std::slice::from_raw_parts(
                        base.add(offset + name_offset).cast::<u16>(),
                        name_length / 2,
                    )
                };
                let name = String::from_utf16_lossy(utf16);
                if name != "." && name != ".." {
                    names.push(name.into_bytes());
                }
            }
            if entry.next_entry_offset == 0 {
                break;
            }
            let next = entry.next_entry_offset as usize;
            if next < name_offset || offset.checked_add(next).is_none() {
                return Err(ArtifactError::corrupt(
                    "Private directory entry has an invalid extent.",
                ));
            }
            offset += next;
        }
    }
    let after = directory.stamp()?;
    if before != after {
        return Err(ArtifactError::corrupt(
            "Private directory changed during enumeration.",
        ));
    }
    names.sort();
    Ok(names)
}

fn rename_inspected_file(
    directory: &File,
    from: &str,
    expected: &FileStamp,
    to: &str,
    replace: bool,
) -> Result<(), ArtifactError> {
    let source = nt_open_at_with(
        directory,
        from,
        GENERIC_READ | DELETE | READ_CONTROL | SYNCHRONIZE,
        FILE_OPEN,
        FILE_NON_DIRECTORY_FILE,
        0,
        FILE_SHARE_READ,
        None,
    )
    .map_err(map_io)?;
    let source = file_from_handle(source, true, None).map_err(map_io)?;
    if !same_file_entry(expected, &source.stamp()?) {
        return Err(ArtifactError::denied());
    }
    rename_handle(directory, &source.file, to, replace).map_err(map_io)
}

fn rename_handle(directory: &File, source: &StdFile, to: &str, replace: bool) -> io::Result<()> {
    if !simple_name(to) {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "invalid private rename name",
        ));
    }
    if replace {
        match open_regular_file(directory, to, None, true) {
            Ok(_) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
    }
    let name: Vec<u16> = to.encode_utf16().collect();
    let name_offset = std::mem::offset_of!(FileRenameInfo, file_name);
    let total = name_offset + name.len() * std::mem::size_of::<u16>();
    let mut storage = vec![0u64; total.div_ceil(8)];
    let info = storage.as_mut_ptr().cast::<FileRenameInfo>();
    unsafe {
        (*info).replace_if_exists = u32::from(replace);
        (*info).root_directory = directory.file.as_raw_handle();
        (*info).file_name_length = (name.len() * std::mem::size_of::<u16>()) as Dword;
        std::ptr::copy_nonoverlapping(
            name.as_ptr(),
            storage
                .as_mut_ptr()
                .cast::<u8>()
                .add(name_offset)
                .cast::<u16>(),
            name.len(),
        );
    }
    let mut io_status = IoStatusBlock {
        status: 0,
        information: 0,
    };
    // NtSetInformationFile(FileRenameInformation) accepts the same
    // RootDirectory-relative descriptor and, unlike some
    // SetFileInformationByHandle paths, does not rewalk an ancestor path.
    let status = unsafe {
        NtSetInformationFile(
            source.as_raw_handle(),
            &mut io_status,
            storage.as_mut_ptr().cast(),
            total as Dword,
            10, // FileRenameInformation
        )
    };
    if status < 0 {
        Err(nt_error(status))
    } else {
        Ok(())
    }
}

fn unlink_at(
    directory: &File,
    name: &str,
    expected: Option<&FileStamp>,
) -> Result<(), ArtifactError> {
    let file = nt_open_at(
        directory,
        name,
        GENERIC_READ | DELETE | FILE_WRITE_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
        FILE_OPEN,
        FILE_NON_DIRECTORY_FILE,
        0,
    )
    .map_err(map_io)?;
    let file = file_from_handle(file, true, None).map_err(map_io)?;
    let stamp = file.stamp()?;
    if let Some(expected) = expected
        && !same_file_entry(expected, &stamp)
    {
        return Err(ArtifactError::denied());
    }
    #[cfg(test)]
    mutation_tests::before_mutation("unlink", name);
    if stamp.attributes & FILE_ATTRIBUTE_READONLY != 0 {
        set_readonly(&file.file, false).map_err(map_io)?;
    }
    delete_handle(&file.file).map_err(map_io)
}

fn delete_handle(file: &StdFile) -> io::Result<()> {
    let mut info = FileDispositionInfo { delete_file: 1 };
    let status = unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle(),
            FILE_DISPOSITION_INFO_CLASS,
            (&mut info as *mut FileDispositionInfo).cast(),
            std::mem::size_of::<FileDispositionInfo>() as Dword,
        )
    };
    if status == 0 {
        return Err(io_error());
    }
    Ok(())
}

#[cfg(test)]
mod mutation_tests {
    use super::*;
    use std::cell::RefCell;

    type MutationHook = (&'static str, &'static str, Box<dyn FnOnce()>);
    thread_local! {
        static HOOK: RefCell<Option<MutationHook>> = RefCell::new(None);
    }

    fn on_mutation(operation: &'static str, name: &'static str, callback: impl FnOnce() + 'static) {
        HOOK.with_borrow_mut(|hook| {
            assert!(
                hook.replace((operation, name, Box::new(callback)))
                    .is_none()
            );
        });
    }

    pub(super) fn before_mutation(operation: &str, name: &str) {
        let callback = HOOK.with_borrow_mut(|hook| {
            if hook
                .as_ref()
                .is_some_and(|(op, leaf, _)| *op == operation && *leaf == name)
            {
                hook.take().map(|(_, _, callback)| callback)
            } else {
                None
            }
        });
        if let Some(callback) = callback {
            callback();
        }
    }

    struct Root(PathBuf);

    impl Root {
        fn new() -> Self {
            Self(std::env::temp_dir().join(random_id("artifact-mutation-").unwrap()))
        }
    }

    impl Drop for Root {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn try_substitute(source: &Path) {
        let moved = source.with_extension("moved");
        let result = fs::rename(source, &moved);
        if result.is_ok() {
            fs::write(source, b"wrong bytes").unwrap();
        }
        assert!(
            result.is_err(),
            "produced bytes could be swapped at {source:?}"
        );
    }

    #[test]
    fn staging_payload_cannot_be_substituted_after_hashing() {
        let root = Root::new();
        let instance = "1".repeat(32);
        let session = "2".repeat(32);
        let project = "3".repeat(32);
        let job = format!("{instance}-{}", "4".repeat(32));
        let scope = VerifiedScope::new(&instance, &session, &project).unwrap();
        let owner = Owner::new(&instance, &session, &project, &job).unwrap();
        let store = ArtifactStore::open(&root.0, scope).unwrap();
        let bytes = b"staged source";
        let mut writer = store.begin_staging(&owner, bytes.len() as u64).unwrap();
        writer.append(bytes).unwrap();
        let artifact = root
            .0
            .join("instances")
            .join(instance)
            .join("artifacts-v1")
            .join(writer.artifact_id());
        let part = artifact.join(PAYLOAD_PART);
        on_mutation("staging", PAYLOAD_PART, move || try_substitute(&part));
        let descriptor = writer
            .finish(json!({"kind": "binary", "media_type": "application/octet-stream"}))
            .unwrap();
        assert_eq!(fs::read(artifact.join(PAYLOAD_NAME)).unwrap(), bytes);
        assert_eq!(descriptor["sha256"], format!("{:x}", Sha256::digest(bytes)));
    }

    #[test]
    fn record_temp_cannot_be_substituted_after_sync() {
        let root = Root::new();
        let directory = open_or_create_bridge(&root.0).unwrap();
        let temporary = root.0.join(RECORD_TEMP);
        on_mutation("publish", RECORD_NAME, move || try_substitute(&temporary));
        let record = json!({"version": 1, "state": "test"});
        write_record_atomic(&directory, &record).unwrap();
        assert_eq!(
            fs::read(root.0.join(RECORD_NAME)).unwrap(),
            serde_json::to_vec(&record).unwrap(),
        );
        assert!(!root.0.join(RECORD_TEMP).exists());
    }

    #[test]
    fn readonly_cleanup_changes_only_the_verified_file_after_a_name_swap() {
        let root = Root::new();
        let directory = open_or_create_bridge(&root.0).unwrap();
        let canonical = root.0.join(PAYLOAD_NAME);
        let replacement = root.0.join("replacement");
        fs::write(&canonical, b"verified original").unwrap();
        fs::write(&replacement, b"preserve replacement").unwrap();
        for path in [&canonical, &replacement] {
            let mut permissions = fs::metadata(path).unwrap().permissions();
            permissions.set_readonly(true);
            fs::set_permissions(path, permissions).unwrap();
        }
        let displaced = root.0.join("displaced");
        let stamp = stat_at(&directory, PAYLOAD_NAME).unwrap();
        let moved = displaced.clone();
        let name = canonical.clone();
        on_mutation("unlink", PAYLOAD_NAME, move || {
            fs::rename(&name, moved).unwrap();
            fs::rename(replacement, &name).unwrap();
        });
        unlink_at(&directory, PAYLOAD_NAME, Some(&stamp)).unwrap();
        assert!(!displaced.exists());
        assert!(fs::metadata(&canonical).unwrap().permissions().readonly());
        assert_eq!(fs::read(&canonical).unwrap(), b"preserve replacement");
        let mut permissions = fs::metadata(&canonical).unwrap().permissions();
        permissions.set_readonly(false);
        fs::set_permissions(&canonical, permissions).unwrap();
    }

    #[test]
    fn dead_cleanup_holds_the_artifact_lock_until_control_files_are_unlinked() {
        let root = Root::new();
        let instance = "1".repeat(32);
        let scope = VerifiedScope::new(&instance, &"2".repeat(32), &"3".repeat(32)).unwrap();
        let store = ArtifactStore::open(&root.0, scope.clone()).unwrap();
        store.sweep_metadata().unwrap();
        drop(store);

        let now = SystemClock.now_unix_ms();
        let clock = Arc::new(ManualClock::new(now));
        let mut evidence = MaintenanceEvidence::default();
        evidence.dead_instances.insert(instance.clone());
        maintain_with_clock(&root.0, &evidence, clock.clone()).unwrap();
        clock.advance(TOMBSTONE_MS + 1);
        let path = root.0.clone();
        on_mutation("unlink", CLOCK_NAME, move || {
            let competing = ArtifactStore::open(&path, scope).unwrap();
            let error = competing
                .inner
                .try_lock()
                .err()
                .expect("cleanup released the lock");
            assert!(error.message().contains("lock is busy"), "{error:?}");
        });
        maintain_with_clock(&root.0, &evidence, clock).unwrap();
        assert!(!root.0.join("instances").join(instance).exists());
    }
}

fn remove_directory_at(
    parent: &File,
    name: &str,
    expected: Option<&FileStamp>,
) -> Result<(), ArtifactError> {
    let file = nt_open_at(
        parent,
        name,
        DELETE | FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
        FILE_OPEN,
        FILE_DIRECTORY_FILE,
        0,
    )
    .map_err(map_io)?;
    let handle = file.as_raw_handle();
    let attributes = reject_attribute_tag(handle).map_err(map_io)?;
    if attributes & FILE_ATTRIBUTE_DIRECTORY == 0 {
        return Err(ArtifactError::denied());
    }
    let stamp =
        file_stamp(&file, file_id(file.as_raw_handle()).map_err(map_io)?).map_err(map_io)?;
    if let Some(expected) = expected
        && !same_file_entry(expected, &stamp)
    {
        return Err(ArtifactError::denied());
    }
    let mut info = FileDispositionInfo { delete_file: 1 };
    let status = unsafe {
        SetFileInformationByHandle(
            handle,
            FILE_DISPOSITION_INFO_CLASS,
            (&mut info as *mut FileDispositionInfo).cast(),
            std::mem::size_of::<FileDispositionInfo>() as Dword,
        )
    };
    if status == 0 {
        return Err(map_io(io_error()));
    }
    Ok(())
}

fn same_file_entry(left: &FileStamp, right: &FileStamp) -> bool {
    left.id == right.id
        && left.attributes == right.attributes
        && (is_directory_stamp(left)
            || (left.size == right.size
                && left.created == right.created
                && left.modified == right.modified))
}

fn sync_directory(directory: &File) -> Result<(), ArtifactError> {
    // Rust calls FlushFileBuffers on this held, write-capable directory
    // handle. A failed flush must not be reported as durable publication.
    directory.sync_all().map_err(map_io)
}

fn read_regular_at(
    directory: &File,
    name: &str,
    max_bytes: u64,
) -> Result<Option<(Vec<u8>, FileStamp)>, ArtifactError> {
    let file = match open_stable_file(directory, name, None, false) {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(map_io(error)),
    };
    read_bounded_file(&file, directory, name, max_bytes).map(Some)
}

fn read_bounded_file(
    file: &File,
    directory: &File,
    name: &str,
    max_bytes: u64,
) -> Result<(Vec<u8>, FileStamp), ArtifactError> {
    let stamp = file.stamp()?;
    let length = stamp.size;
    if length > max_bytes {
        return Err(ArtifactError::corrupt(
            "Private artifact journal exceeds the size limit.",
        ));
    }
    let mut bytes = vec![0u8; length as usize];
    if length > 0 {
        file.read_exact_at(&mut bytes, 0).map_err(map_io)?;
    }
    let current = stat_at(directory, name).map_err(map_io)?;
    if !same_file_entry(&stamp, &current) || stamp != file.stamp()? {
        return Err(ArtifactError::corrupt(
            "Private artifact journal changed while being read.",
        ));
    }
    Ok((bytes, stamp))
}

fn private_metadata_directory(path: &Path, access: Dword) -> Result<File, ArtifactError> {
    walk_private_directory(path, false, access).map_err(map_io)
}

fn walk_private_directory(path: &Path, create: bool, access: Dword) -> io::Result<File> {
    let directory = walk_directory(path, create, access)?;
    verify_private_acl(directory.file.as_raw_handle())?;
    Ok(directory)
}

pub(crate) fn prepare_bridge_directory(path: &Path) -> io::Result<()> {
    walk_private_directory(path, true, DIRECTORY_READ).map(drop)
}

fn metadata_leaf(path: &Path) -> Result<(&Path, &str), ArtifactError> {
    path.parent()
        .zip(path.file_name().and_then(|name| name.to_str()))
        .ok_or_else(ArtifactError::denied)
}

pub(crate) fn trusted_metadata_directory(path: &Path) -> bool {
    private_metadata_directory(path, DIRECTORY_READ).is_ok()
}

pub(crate) fn list_metadata_directory(path: &Path) -> Result<Vec<PathBuf>, ArtifactError> {
    list_optional_metadata_directory(path)?.ok_or_else(ArtifactError::unavailable)
}

pub(crate) fn list_optional_metadata_directory(
    path: &Path,
) -> Result<Option<Vec<PathBuf>>, ArtifactError> {
    let directory = match walk_private_directory(path, false, DIRECTORY_READ) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        result => result.map_err(map_io)?,
    };
    Ok(Some(
        list_directory(&directory)?
            .into_iter()
            .filter_map(|name| String::from_utf8(name).ok())
            .map(|name| path.join(name))
            .collect(),
    ))
}

pub(crate) fn read_metadata_file(
    path: &Path,
    max_bytes: u64,
) -> Result<Option<Vec<u8>>, ArtifactError> {
    let (parent, name) = metadata_leaf(path)?;
    let directory = private_metadata_directory(parent, DIRECTORY_READ)?;
    Ok(read_regular_at(&directory, name, max_bytes)?.map(|(bytes, _)| bytes))
}

pub(crate) fn sync_metadata_json(
    path: &Path,
    max_bytes: u64,
    validate: impl Fn(&Value) -> bool,
) -> Result<(), ArtifactError> {
    let (parent, name) = metadata_leaf(path)?;
    let directory = private_metadata_directory(parent, DIRECTORY_READ)?;
    sync_regular_json(&directory, name, max_bytes, validate)
}

fn sync_regular_json(
    directory: &File,
    name: &str,
    max_bytes: u64,
    validate: impl Fn(&Value) -> bool,
) -> Result<(), ArtifactError> {
    let file = open_stable_file(directory, name, None, true).map_err(map_io)?;
    let (bytes, _) = read_bounded_file(&file, directory, name, max_bytes)?;
    let value = serde_json::from_slice(&bytes)
        .map_err(|_| ArtifactError::corrupt("The private journal is not valid JSON."))?;
    if !validate(&value) {
        return Err(ArtifactError::corrupt(
            "The private journal identity does not match the accepted operation.",
        ));
    }
    file.sync_all().map_err(map_io)
}

pub(crate) fn sync_metadata_directory(path: &Path) -> Result<(), ArtifactError> {
    sync_directory(&private_metadata_directory(path, DIRECTORY_WRITE)?)
}

pub(crate) fn publish_metadata_file(
    path: &Path,
    temporary: &str,
    bytes: &[u8],
    before_directory_sync: impl FnOnce() -> Result<(), ArtifactError>,
) -> Result<(), ArtifactError> {
    let (parent, name) = metadata_leaf(path)?;
    let directory = private_metadata_directory(parent, DIRECTORY_WRITE)?;
    persist_bytes(&directory, temporary, name, bytes, true).map_err(map_io)?;
    before_directory_sync()?;
    sync_directory(&directory)
}

fn check_inspected_file(
    directory: &File,
    name: &str,
    stamp: &FileStamp,
) -> Result<(), ArtifactError> {
    if !simple_name(name) {
        return Err(ArtifactError::denied());
    }
    let current = stat_at(directory, name).map_err(map_io)?;
    if !is_regular_stamp(&current) || !same_file_entry(stamp, &current) {
        return Err(ArtifactError::denied());
    }
    Ok(())
}

fn unlink_inspected_file(
    directory: &File,
    name: &str,
    stamp: &FileStamp,
) -> Result<(), ArtifactError> {
    check_inspected_file(directory, name, stamp)?;
    unlink_at(directory, name, Some(stamp))
}

fn clear_private_temporary(directory: &File, name: &str, limit: u64) -> Result<(), ArtifactError> {
    if let Some((_, stamp)) = read_regular_at(directory, name, limit)? {
        unlink_inspected_file(directory, name, &stamp)?;
    }
    Ok(())
}

fn read_clock_watermark(root: &File) -> Result<u64, ArtifactError> {
    let Some((bytes, _stamp)) = read_regular_at(root, CLOCK_NAME, 4_096)? else {
        return Ok(0);
    };
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|_| ArtifactError::corrupt("Malformed private clock journal."))?;
    if value.get("version").and_then(Value::as_u64) != Some(1) {
        return Err(ArtifactError::corrupt("Malformed private clock journal."));
    }
    value
        .get("watermark_unix_ms")
        .and_then(Value::as_u64)
        .filter(|value| *value <= MAX_SAFE_INTEGER)
        .ok_or_else(|| ArtifactError::corrupt("Malformed private clock watermark."))
}

fn write_clock_watermark(root: &File, watermark: u64) -> Result<(), ArtifactError> {
    let bytes = serde_json::to_vec(&json!({
        "version": 1,
        "watermark_unix_ms": watermark.min(MAX_SAFE_INTEGER),
    }))
    .map_err(|_| ArtifactError::io())?;
    clear_private_temporary(root, CLOCK_TEMP, 4096)?;
    persist_bytes(root, CLOCK_TEMP, CLOCK_NAME, &bytes, true).map_err(map_io)?;
    sync_directory(root)
}

fn persist_bytes(
    directory: &File,
    temporary: &str,
    name: &str,
    bytes: &[u8],
    replace: bool,
) -> io::Result<()> {
    // Sharing excludes writers and delete opens from creation through
    // publication. Rename and failure cleanup both consume this exact handle.
    let mut file = create_private_file_with_share(directory, temporary, FILE_SHARE_READ)?;
    let result = file
        .write_all(bytes)
        .and_then(|_| file.sync_all())
        .and_then(|_| {
            #[cfg(test)]
            mutation_tests::before_mutation("publish", name);
            rename_handle(directory, &file, name, replace)
        });
    if result.is_err() {
        let _ = delete_handle(&file);
    }
    result?;
    file.sync_all()
}

fn write_ready_record(
    directory: &File,
    artifact: &Value,
    leases: &[Value],
) -> Result<(), ArtifactError> {
    let record = json!({
        "version": 1,
        "state": "ready",
        "artifact": artifact,
        "leases": leases,
    });
    write_record_atomic(directory, &record)
}

fn write_record_atomic(directory: &File, value: &Value) -> Result<(), ArtifactError> {
    let bytes = serde_json::to_vec(value).map_err(|_| ArtifactError::io())?;
    if bytes.len() as u64 > MAX_RECORD_BYTES {
        return Err(ArtifactError::invalid(
            "Artifact journal exceeds the size limit.",
        ));
    }
    clear_private_temporary(directory, RECORD_TEMP, MAX_RECORD_BYTES)
        .map_err(|_| ArtifactError::io())?;
    persist_bytes(directory, RECORD_TEMP, RECORD_NAME, &bytes, true).map_err(map_io)?;
    sync_directory(directory)
}

fn hash_file(file: &File, length: u64) -> Result<String, ArtifactError> {
    let mut hasher = Sha256::new();
    let mut buffer = vec![0u8; 65_536];
    let mut offset = 0u64;
    while offset < length {
        let chunk = (length - offset).min(buffer.len() as u64) as usize;
        file.read_exact_at(&mut buffer[..chunk], offset)
            .map_err(|_| ArtifactError::io())?;
        hasher.update(&buffer[..chunk]);
        offset += chunk as u64;
    }
    Ok(format!("{:x}", hasher.finalize()))
}

fn valid_sha256(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

struct ProducerManifest<'a> {
    owner: Owner,
    created: u64,
    reserved: u64,
    byte_count: Option<u64>,
    format: &'a Value,
    digest: Option<&'a str>,
}

fn producer_manifest<'a>(
    record: &'a Value,
    artifact_id: &str,
    staged: bool,
) -> Result<ProducerManifest<'a>, ArtifactError> {
    let malformed =
        || ArtifactError::corrupt("Malformed private artifact producer manifest.").keep_staging();
    if record["artifact_id"].as_str() != Some(artifact_id) || !valid_durability(record) {
        return Err(malformed());
    }
    let owner = record_owner(record).ok_or_else(malformed)?;
    if record
        .get("job_id")
        .is_some_and(|job_id| job_id.as_str() != Some(&owner.job_id))
    {
        return Err(malformed());
    }
    let created = record["created_unix_ms"]
        .as_u64()
        .filter(|value| *value <= MAX_SAFE_INTEGER)
        .ok_or_else(malformed)?;
    let reserved = record["reserved_bytes"].as_u64().ok_or_else(malformed)?;
    let byte_count = if staged {
        Some(record["byte_count"].as_u64().ok_or_else(malformed)?)
    } else {
        record
            .get("expected_bytes")
            .filter(|value| !value.is_null())
            .map(|value| value.as_u64().ok_or_else(malformed))
            .transpose()?
    };
    let format = record
        .get("format")
        .filter(|format| format.is_object())
        .ok_or_else(malformed)?;
    let digest = record
        .get("expected_sha256")
        .filter(|value| !value.is_null())
        .map(|value| {
            value
                .as_str()
                .filter(|digest| valid_sha256(digest))
                .ok_or_else(malformed)
        })
        .transpose()?;
    Ok(ProducerManifest {
        owner,
        created,
        reserved,
        byte_count,
        format,
        digest,
    })
}

fn read_record(directory: &File) -> Result<Option<Value>, ArtifactError> {
    let Some((bytes, _stamp)) = read_regular_at(directory, RECORD_NAME, MAX_RECORD_BYTES)? else {
        return Ok(None);
    };
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|_| ArtifactError::corrupt("Malformed private artifact journal."))?;
    if !value.is_object() || value.get("version").and_then(Value::as_u64) != Some(1) {
        return Err(ArtifactError::corrupt(
            "Malformed private artifact journal.",
        ));
    }
    Ok(Some(value))
}

fn read_staged(directory: &File) -> Result<Option<Value>, ArtifactError> {
    let Some((bytes, _stamp)) = read_regular_at(directory, STAGED_NAME, MAX_RECORD_BYTES)? else {
        return Ok(None);
    };
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|_| ArtifactError::corrupt("Malformed staged artifact manifest."))?;
    if !value.is_object()
        || value.get("version").and_then(Value::as_u64) != Some(1)
        || value.get("state").and_then(Value::as_str) != Some("staging")
        || !valid_durability(&value)
    {
        return Err(ArtifactError::corrupt(
            "Malformed staged artifact manifest.",
        ));
    }
    Ok(Some(value))
}

fn valid_durability(value: &Value) -> bool {
    match value.get("durability") {
        None => true,
        Some(marker) => matches!(marker.as_str(), Some("atomic_unsynced" | "file_synced")),
    }
}

fn read_reservation(directory: &File) -> Result<Option<Value>, ArtifactError> {
    let Some((bytes, _stamp)) = read_regular_at(directory, RESERVATION_NAME, MAX_RECORD_BYTES)?
    else {
        return Ok(None);
    };
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|_| ArtifactError::corrupt("Malformed artifact reservation."))?;
    if !value.is_object()
        || value.get("version").and_then(Value::as_u64) != Some(1)
        || !matches!(
            value.get("state").and_then(Value::as_str),
            Some("reserving" | "reserved" | "staging")
        )
    {
        return Err(ArtifactError::corrupt("Malformed artifact reservation."));
    }
    Ok(Some(value))
}

fn read_charge_manifest(directory: &File) -> Result<Option<Value>, ArtifactError> {
    if let Some(record) = read_record(directory)? {
        return Ok(Some(record));
    }
    if let Some(staged) = read_staged(directory)? {
        return Ok(Some(staged));
    }
    read_reservation(directory)
}

fn read_staging_manifest(directory: &File) -> Result<Option<Value>, ArtifactError> {
    if let Some(record) = read_record(directory)? {
        return Ok(
            (record.get("state").and_then(Value::as_str) == Some("staging")).then_some(record),
        );
    }
    if let Some(staged) = read_staged(directory)? {
        return Ok(Some(staged));
    }
    read_reservation(directory)
}

fn record_owner(record: &Value) -> Option<Owner> {
    record.get("owner").and_then(Owner::from_value).or_else(|| {
        record
            .get("artifact")
            .and_then(|artifact| artifact.get("owner"))
            .and_then(Owner::from_value)
    })
}

fn artifact_created(artifact: &Value) -> Result<u64, ArtifactError> {
    artifact
        .get("created_unix_ms")
        .and_then(Value::as_u64)
        .filter(|value| *value <= MAX_SAFE_INTEGER)
        .ok_or_else(|| ArtifactError::corrupt("Malformed artifact timestamp."))
}

fn leases_from_record(record: &Value) -> Result<Vec<Value>, ArtifactError> {
    let leases = record
        .get("leases")
        .and_then(Value::as_array)
        .ok_or_else(|| ArtifactError::corrupt("Malformed artifact lease list."))?;
    if leases.len() > 32 {
        return Err(ArtifactError::corrupt("Too many artifact leases."));
    }
    for lease in leases {
        let Some(object) = lease.as_object() else {
            return Err(ArtifactError::corrupt("Malformed artifact lease."));
        };
        if object.len() != 3
            || !object.contains_key("lease_id")
            || !object.contains_key("expires_unix_ms")
            || !object.contains_key("released")
            || !lease
                .get("lease_id")
                .and_then(Value::as_str)
                .is_some_and(valid_lease_id)
            || lease
                .get("expires_unix_ms")
                .and_then(Value::as_u64)
                .is_none()
            || lease.get("released").and_then(Value::as_bool).is_none()
        {
            return Err(ArtifactError::corrupt("Malformed artifact lease."));
        }
    }
    Ok(leases.clone())
}

fn prune_released_leases(leases: &mut Vec<Value>, keep: usize) {
    let mut released: Vec<usize> = leases
        .iter()
        .enumerate()
        .filter(|(_, lease)| lease.get("released").and_then(Value::as_bool) == Some(true))
        .map(|(index, _)| index)
        .collect();
    while released.len() > keep {
        let index = released.remove(0);
        leases.remove(index);
        for remaining in &mut released {
            if *remaining > index {
                *remaining -= 1;
            }
        }
    }
}

fn is_known_artifact_file(name: &[u8]) -> bool {
    if matches!(
        name,
        b"record.json"
            | b"record.json.tmp"
            | b"staged.json"
            | b"reservation.json"
            | b"payload"
            | b"payload.part"
            | b".render-copy-active"
            | b".render-copy.ps1"
    ) {
        return true;
    }
    for base in [
        b"reservation.json".as_slice(),
        b"staged.json".as_slice(),
        b"record.json".as_slice(),
    ] {
        if let Some(rest) = name.strip_prefix(base)
            && let Some(suffix) = rest.strip_prefix(b".")
            && let Some(session) = suffix.strip_suffix(b".tmp")
        {
            return session.len() == 32
                && session
                    .iter()
                    .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(byte));
        }
    }
    false
}

struct CleanupInventory {
    parent: File,
    name: String,
    directory: File,
    stamp: FileStamp,
    entries: BTreeMap<String, FileStamp>,
}

impl CleanupInventory {
    fn capture(parent: &File, name: &str, directory: File) -> Result<Self, ArtifactError> {
        Self::capture_directory(parent, name, directory, false)
    }

    fn capture_worker(parent: &File, name: &str, directory: File) -> Result<Self, ArtifactError> {
        Self::capture_directory(parent, name, directory, true)
    }

    fn capture_directory(
        parent: &File,
        name: &str,
        directory: File,
        _worker: bool,
    ) -> Result<Self, ArtifactError> {
        let stamp = directory.stamp()?;
        let bound = stat_at(parent, name).map_err(map_io)?;
        let parent_stamp = parent.stamp()?;
        if !is_directory_stamp(&stamp)
            || !is_directory_stamp(&parent_stamp)
            || stamp.id.volume != parent_stamp.id.volume
            || !same_file_entry(&stamp, &bound)
        {
            return Err(ArtifactError::denied());
        }
        let mut entries = BTreeMap::new();
        for name in list_directory(&directory)? {
            let name = String::from_utf8(name).map_err(|_| ArtifactError::denied())?;
            if !simple_name(&name) {
                return Err(ArtifactError::denied());
            }
            let child = stat_at(&directory, &name).map_err(map_io)?;
            if child.id.volume != stamp.id.volume {
                return Err(ArtifactError::denied());
            }
            if is_directory_stamp(&child) {
                entries.insert(name, child);
                continue;
            }
            if !is_regular_stamp(&child) {
                return Err(ArtifactError::denied());
            }
            // File entries are additionally verified through an opened handle
            // so devices, reparse points, hard links and alternate streams are
            // rejected before any deletion plan is applied.  Frozen worker
            // snapshots are the only deliberately read-only exception.
            let opened = open_regular_file(&directory, &name, None, true).map_err(map_io)?;
            let current = opened.stamp()?;
            if !same_file_entry(&child, &current) {
                return Err(ArtifactError::denied());
            }
            entries.insert(name, current);
        }
        Ok(Self {
            parent: parent.try_clone().map_err(map_io)?,
            name: name.to_owned(),
            directory,
            stamp,
            entries,
        })
    }

    fn check_binding(&self) -> Result<(), ArtifactError> {
        let bound = stat_at(&self.parent, &self.name).map_err(map_io)?;
        let parent = self.parent.stamp()?;
        if !same_file_entry(&self.stamp, &bound) || !is_directory_stamp(&parent) {
            return Err(ArtifactError::denied());
        }
        Ok(())
    }

    fn check_entry(&self, name: &str) -> Result<(), ArtifactError> {
        let expected = self.entries.get(name).ok_or_else(ArtifactError::denied)?;
        let current = stat_at(&self.directory, name).map_err(map_io)?;
        if !same_file_entry(expected, &current) {
            return Err(ArtifactError::denied());
        }
        Ok(())
    }

    fn check_complete(&self) -> Result<(), ArtifactError> {
        self.check_binding()?;
        let names = list_directory(&self.directory)?;
        if !names
            .iter()
            .map(Vec::as_slice)
            .eq(self.entries.keys().map(|name| name.as_bytes()))
        {
            return Err(ArtifactError::denied());
        }
        for name in self.entries.keys() {
            self.check_entry(name)?;
        }
        Ok(())
    }

    fn child(&self, name: &str) -> Result<Self, ArtifactError> {
        self.check_entry(name)?;
        let directory =
            open_existing_child_directory(&self.directory, name, false).map_err(map_io)?;
        let child = Self::capture(&self.directory, name, directory)?;
        if !same_file_entry(&self.entries[name], &child.stamp) {
            return Err(ArtifactError::denied());
        }
        Ok(child)
    }

    fn rename(&mut self, from: &str, to: &str) -> Result<(), ArtifactError> {
        self.check_binding()?;
        let expected = self.entries.get(from).ok_or_else(ArtifactError::denied)?;
        rename_inspected_file(&self.directory, from, expected, to, false)?;
        let expected = self
            .entries
            .remove(from)
            .ok_or_else(ArtifactError::denied)?;
        let actual = stat_at(&self.directory, to).map_err(map_io)?;
        if expected.id != actual.id {
            return Err(ArtifactError::denied());
        }
        self.entries.insert(to.to_owned(), actual);
        Ok(())
    }

    fn require_regular(&self, name: &str, private: bool) -> Result<(), ArtifactError> {
        self.require_regular_links(name, private, 1)
    }

    fn require_regular_links(
        &self,
        name: &str,
        private: bool,
        links: u32,
    ) -> Result<(), ArtifactError> {
        let stamp = self.entries.get(name).ok_or_else(ArtifactError::denied)?;
        if !is_regular_stamp(stamp) {
            return Err(ArtifactError::denied());
        }
        if private {
            let file = open_regular_file(&self.directory, name, None, true).map_err(map_io)?;
            if link_count(file.file.as_raw_handle()).map_err(map_io)? != links {
                return Err(ArtifactError::denied());
            }
        }
        Ok(())
    }

    fn lock_if_present(&self, name: &str) -> Result<Option<StdFile>, ArtifactError> {
        let Some(stamp) = self.entries.get(name) else {
            return Ok(None);
        };
        let file = open_regular_file(&self.directory, name, None, true).map_err(map_io)?;
        if !same_file_entry(stamp, &file.stamp()?) {
            return Err(ArtifactError::denied());
        }
        try_exclusive_lock(&file.file)?;
        self.check_entry(name)?;
        Ok(Some(file.into_std()))
    }

    fn unlink(&self, name: &str) -> Result<(), ArtifactError> {
        self.check_binding()?;
        self.check_entry(name)?;
        let stamp = self.entries.get(name).ok_or_else(ArtifactError::denied)?;
        if !is_regular_stamp(stamp) {
            return Err(ArtifactError::denied());
        }
        unlink_at(&self.directory, name, Some(stamp))
    }

    fn remove_directory(&self) -> Result<(), ArtifactError> {
        self.check_binding()?;
        remove_directory_at(&self.parent, &self.name, Some(&self.stamp))
    }
}

fn artifact_cleanup_inventory(
    root: &File,
    artifact_id: &str,
    directory: File,
) -> Result<CleanupInventory, ArtifactError> {
    verify_private_acl(directory.file.as_raw_handle()).map_err(map_io)?;
    let inventory = CleanupInventory::capture(root, artifact_id, directory)?;
    for name in inventory.entries.keys() {
        if !is_known_artifact_file(name.as_bytes()) {
            return Err(ArtifactError::corrupt(
                "Unknown artifact entry pins cleanup.",
            ));
        }
        inventory.require_regular(name, true)?;
    }
    verify_render_copy_residue(&inventory.directory, artifact_id, &inventory)?;
    Ok(inventory)
}

/// A settled render-copy reservation can retain its private PowerShell helper
/// after the helper published a terminal result and removed `.render-copy-active`.
/// Lua removes the script on its normal path; an interruption before that
/// removal must not pin the artifact forever. This accepts the script only when
/// the reservation is an exact render_copy owner and a token-bound terminal
/// result record exists. An active marker or unrelated/foreign residue pins.
fn verify_render_copy_residue(
    directory: &File,
    artifact_id: &str,
    inventory: &CleanupInventory,
) -> Result<(), ArtifactError> {
    let has_script = inventory.entries.contains_key(RENDER_COPY_SCRIPT);
    let has_active = inventory.entries.contains_key(RENDER_COPY_ACTIVE);
    if !has_script && !has_active {
        return Ok(());
    }
    if has_active {
        return Err(ArtifactError::corrupt(
            "An active render copy pins artifact cleanup.",
        ));
    }
    let reservation = read_reservation(directory)?
        .ok_or_else(|| ArtifactError::corrupt("Render copy residue has no reservation."))?;
    if reservation.get("producer_kind").and_then(Value::as_str) != Some("render_copy")
        || artifact_manifest_owner(&reservation, artifact_id).is_none()
    {
        return Err(ArtifactError::corrupt(
            "Render copy residue does not belong to the exact artifact owner.",
        ));
    }
    let mut terminal = false;
    for (name, stamp) in &inventory.entries {
        let Some(token) = name
            .strip_prefix("staged.json.")
            .and_then(|suffix| suffix.strip_suffix(".tmp"))
        else {
            continue;
        };
        if token.len() != 32
            || !token
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        {
            continue;
        }
        let Some((bytes, read_stamp)) = read_regular_at(directory, name, MAX_CONTROL_BYTES)? else {
            return Err(ArtifactError::corrupt(
                "Render copy terminal result disappeared.",
            ));
        };
        if !same_file_entry(stamp, &read_stamp) {
            return Err(ArtifactError::corrupt(
                "Render copy terminal result changed during inspection.",
            ));
        }
        let value: Value = serde_json::from_slice(&bytes)
            .map_err(|_| ArtifactError::corrupt("Render copy terminal result is malformed."))?;
        let result = value.get("result").and_then(Value::as_str);
        if value.get("version").and_then(Value::as_u64) == Some(1)
            && value.get("token").and_then(Value::as_str) == Some(token)
            && matches!(
                result,
                Some("copied" | "path_denied" | "source_changed" | "cancelled" | "deadline" | "io")
            )
        {
            terminal = true;
        }
    }
    if !terminal {
        return Err(ArtifactError::corrupt(
            "Render copy helper residue has no terminal result proof.",
        ));
    }
    Ok(())
}

fn artifact_manifest_owner(record: &Value, artifact_id: &str) -> Option<Owner> {
    let manifest = match record["state"].as_str()? {
        "ready" => record
            .get("artifact")
            .filter(|value| artifact_schema().is_valid(value))?,
        "staging" | "reserving" | "reserved" | "retired" => record,
        _ => return None,
    };
    let owner = Owner::from_value(manifest.get("owner")?)?;
    (manifest["artifact_id"].as_str() == Some(artifact_id)
        && manifest
            .get("job_id")
            .is_none_or(|id| id.as_str() == Some(&owner.job_id)))
    .then_some(owner)
}

fn read_cleanup_owner(directory: &File, artifact_id: &str) -> Result<Option<Owner>, ArtifactError> {
    let mut result = None;
    for manifest in [
        read_record(directory)?,
        read_staged(directory)?,
        read_reservation(directory)?,
    ]
    .into_iter()
    .flatten()
    {
        let owner = artifact_manifest_owner(&manifest, artifact_id).ok_or_else(|| {
            ArtifactError::corrupt("Artifact cleanup manifest has invalid ownership.")
        })?;
        if result.as_ref().is_some_and(|expected| expected != &owner) {
            return Err(ArtifactError::corrupt(
                "Artifact cleanup manifests disagree on ownership.",
            ));
        }
        result = Some(owner);
    }
    Ok(result)
}

fn remove_artifact_inventory(inventory: &CleanupInventory) -> Result<bool, ArtifactError> {
    inventory.check_complete()?;
    for name in inventory.entries.keys() {
        if !matches!(name.as_str(), RESERVATION_NAME | STAGED_NAME | RECORD_NAME) {
            inventory.unlink(name)?;
        }
    }
    for name in [RESERVATION_NAME, STAGED_NAME, RECORD_NAME] {
        if inventory.entries.contains_key(name) {
            inventory.unlink(name)?;
        }
    }
    inventory.remove_directory()?;
    Ok(true)
}

fn remove_artifact_directory(root: &File, artifact_id: &str) -> Result<bool, ArtifactError> {
    if !valid_artifact_id(artifact_id) {
        return Ok(false);
    }
    let directory = match open_existing_child_directory(root, artifact_id, true) {
        Ok(directory) => directory,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(true),
        Err(_) => return Ok(false),
    };
    let Ok(inventory) = artifact_cleanup_inventory(root, artifact_id, directory) else {
        return Ok(false);
    };
    remove_artifact_inventory(&inventory)
}

#[derive(Clone, Copy)]
struct UtcState {
    watermark: u64,
    anchor_mono: u64,
}

static UTC_STATES: OnceLock<Mutex<HashMap<(u64, u64), UtcState>>> = OnceLock::new();

fn utc_states() -> &'static Mutex<HashMap<(u64, u64), UtcState>> {
    UTC_STATES.get_or_init(|| Mutex::new(HashMap::new()))
}

#[derive(Clone, Copy, Debug)]
struct MonoWindow {
    retention: u64,
    hardcap: u64,
}

static VERIFIED_HASH_COUNTS: OnceLock<Mutex<HashMap<String, u64>>> = OnceLock::new();
static VERIFIED_HASH_TOTAL: AtomicU64 = AtomicU64::new(0);

fn verified_hash_counts() -> &'static Mutex<HashMap<String, u64>> {
    VERIFIED_HASH_COUNTS.get_or_init(|| Mutex::new(HashMap::new()))
}

fn record_verification_hash(artifact_id: &str) {
    VERIFIED_HASH_TOTAL.fetch_add(1, Ordering::SeqCst);
    *verified_hash_counts()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .entry(artifact_id.to_owned())
        .or_insert(0) += 1;
}

pub fn verification_hash_count_for_tests(artifact_id: &str) -> u64 {
    verified_hash_counts()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .get(artifact_id)
        .copied()
        .unwrap_or(0)
}

pub fn verification_hash_total_for_tests() -> u64 {
    VERIFIED_HASH_TOTAL.load(Ordering::SeqCst)
}

struct MaintenanceJournal {
    first_observed: BTreeMap<String, u64>,
    touched: BTreeSet<String>,
    pinned: BTreeSet<String>,
    dirty: bool,
    compacted: usize,
    recovered: bool,
}

impl MaintenanceJournal {
    fn empty() -> Self {
        Self {
            first_observed: BTreeMap::new(),
            touched: BTreeSet::new(),
            pinned: BTreeSet::new(),
            dirty: false,
            compacted: 0,
            recovered: false,
        }
    }

    fn load(instance: &File) -> Result<Self, ArtifactError> {
        let stamp = match stat_at(instance, MAINTENANCE_NAME) {
            Ok(stamp) => stamp,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(Self::empty()),
            Err(error) => return Err(map_io(error)),
        };
        if !is_regular_stamp(&stamp) {
            return Err(ArtifactError::corrupt(
                "Private maintenance journal is not a regular file.",
            ));
        }
        if stamp.size > MAX_LEGACY_MAINTENANCE_BYTES {
            Self::quarantine(instance, &stamp)?;
            let mut journal = Self::empty();
            journal.recovered = true;
            journal.dirty = true;
            return Ok(journal);
        }
        let Some((bytes, stamp)) =
            read_regular_at(instance, MAINTENANCE_NAME, MAX_LEGACY_MAINTENANCE_BYTES)?
        else {
            return Ok(Self::empty());
        };
        let parsed = serde_json::from_slice::<Value>(&bytes)
            .ok()
            .and_then(|value| {
                if value.get("version").and_then(Value::as_u64) != Some(1) {
                    return None;
                }
                let entries = value.get("first_observed")?.as_object()?;
                let mut first_observed = BTreeMap::new();
                for (key, timestamp) in entries {
                    let timestamp = timestamp
                        .as_u64()
                        .filter(|value| *value <= MAX_SAFE_INTEGER)?;
                    first_observed.insert(key.clone(), timestamp);
                }
                Some(first_observed)
            });
        let Some(first_observed) = parsed else {
            Self::quarantine(instance, &stamp)?;
            let mut journal = Self::empty();
            journal.recovered = true;
            journal.dirty = true;
            return Ok(journal);
        };
        let mut journal = Self {
            first_observed,
            ..Self::empty()
        };
        journal.compact_to_bounds();
        Ok(journal)
    }

    fn quarantine(instance: &File, stamp: &FileStamp) -> Result<(), ArtifactError> {
        rename_inspected_file(instance, MAINTENANCE_NAME, stamp, MAINTENANCE_LEGACY, true)?;
        sync_directory(instance)
    }

    fn touch(&mut self, key: &str) {
        self.touched.insert(key.to_owned());
    }

    fn pin(&mut self, key: &str) {
        self.touched.insert(key.to_owned());
        self.pinned.insert(key.to_owned());
    }

    fn forget(&mut self, key: &str) {
        if self.first_observed.remove(key).is_some() {
            self.dirty = true;
        }
    }

    fn terminal_deadline(
        &mut self,
        key: String,
        evidence_unix_ms: Option<u64>,
        now_unix_ms: u64,
    ) -> u64 {
        self.touched.insert(key.clone());
        let observed = *self.first_observed.entry(key).or_insert_with(|| {
            self.dirty = true;
            now_unix_ms
        });
        evidence_unix_ms.map_or(observed, |evidence| evidence.max(observed))
    }

    fn finish_pass(&mut self, all_scanned: bool) {
        if all_scanned {
            let before = self.first_observed.len();
            self.first_observed
                .retain(|key, _| self.touched.contains(key));
            if self.first_observed.len() != before {
                self.dirty = true;
            }
        }
        self.compact_to_bounds();
        self.touched.clear();
        self.pinned.clear();
    }

    fn compact_to_bounds(&mut self) {
        if self.first_observed.len() > MAX_FIRST_OBSERVED_ENTRIES {
            let mut eligible: Vec<(String, u64)> = Vec::new();
            let mut pinned: Vec<(String, u64)> = Vec::new();
            for (key, timestamp) in &self.first_observed {
                let entry = (key.clone(), *timestamp);
                if self.pinned.contains(key) {
                    pinned.push(entry);
                } else {
                    eligible.push(entry);
                }
            }
            let order = |left: &(String, u64), right: &(String, u64)| {
                left.1.cmp(&right.1).then_with(|| left.0.cmp(&right.0))
            };
            eligible.sort_by(order);
            pinned.sort_by(order);
            let mut kept: BTreeMap<String, u64> = BTreeMap::new();
            for (key, timestamp) in eligible.into_iter().take(MAX_FIRST_OBSERVED_ENTRIES) {
                kept.insert(key, timestamp);
            }
            let remaining = MAX_FIRST_OBSERVED_ENTRIES.saturating_sub(kept.len());
            for (key, timestamp) in pinned.into_iter().take(remaining) {
                kept.insert(key, timestamp);
            }
            let dropped = self.first_observed.len().saturating_sub(kept.len());
            self.first_observed = kept;
            self.compacted = self.compacted.saturating_add(dropped);
            self.dirty = true;
        }
        while self.serialized_len() > MAX_MAINTENANCE_BYTES as usize {
            let victim = self
                .first_observed
                .iter()
                .filter(|(key, _)| self.pinned.contains(*key))
                .max_by(|left, right| left.1.cmp(&right.1).then_with(|| left.0.cmp(&right.0)))
                .or_else(|| {
                    self.first_observed.iter().max_by(|left, right| {
                        left.1.cmp(&right.1).then_with(|| left.0.cmp(&right.0))
                    })
                })
                .map(|(key, _)| key.clone());
            let Some(key) = victim else {
                break;
            };
            self.first_observed.remove(&key);
            self.compacted = self.compacted.saturating_add(1);
            self.dirty = true;
        }
    }

    fn serialized_len(&self) -> usize {
        serde_json::to_vec(&json!({
            "version": 1,
            "first_observed": self.first_observed,
        }))
        .map(|bytes| bytes.len())
        .unwrap_or(usize::MAX)
    }

    fn save(&mut self, instance: &File) -> Result<(), ArtifactError> {
        if !self.dirty {
            return Ok(());
        }
        self.compact_to_bounds();
        let bytes = serde_json::to_vec(&json!({
            "version": 1,
            "first_observed": self.first_observed,
        }))
        .map_err(|_| ArtifactError::io())?;
        if bytes.len() as u64 > MAX_MAINTENANCE_BYTES {
            return Err(ArtifactError::io());
        }
        clear_private_temporary(instance, MAINTENANCE_TEMP, MAX_MAINTENANCE_BYTES)?;
        persist_bytes(instance, MAINTENANCE_TEMP, MAINTENANCE_NAME, &bytes, true)
            .map_err(map_io)?;
        sync_directory(instance)?;
        self.dirty = false;
        Ok(())
    }
}

struct InstanceLock(StdFile);

impl Drop for InstanceLock {
    fn drop(&mut self) {
        let mut overlapped = Overlapped {
            internal: 0,
            internal_high: 0,
            offset: 0,
            offset_high: 0,
            event: std::ptr::null_mut(),
        };
        let _ = unsafe {
            UnlockFileEx(
                self.0.as_raw_handle(),
                0,
                u32::MAX,
                u32::MAX,
                &mut overlapped,
            )
        };
    }
}

fn lock_instance(instance: &File) -> Result<InstanceLock, ArtifactError> {
    verify_private_acl(instance.file.as_raw_handle()).map_err(map_io)?;
    let file = open_or_create_lock_file(instance, MAINTENANCE_LOCK)?;
    try_exclusive_lock(&file)?;
    check_lock_binding(instance, MAINTENANCE_LOCK, &file)?;
    Ok(InstanceLock(file))
}

fn check_lock_binding(directory: &File, name: &str, file: &StdFile) -> Result<(), ArtifactError> {
    let id = file_id(file.as_raw_handle()).map_err(map_io)?;
    if stat_at(directory, name).map_err(map_io)?.id != id {
        return Err(ArtifactError::denied());
    }
    Ok(())
}

fn try_exclusive_lock(file: &StdFile) -> Result<(), ArtifactError> {
    let mut overlapped = Overlapped {
        internal: 0,
        internal_high: 0,
        offset: 0,
        offset_high: 0,
        event: std::ptr::null_mut(),
    };
    let status = unsafe {
        LockFileEx(
            file.as_raw_handle(),
            LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
            0,
            u32::MAX,
            u32::MAX,
            &mut overlapped,
        )
    };
    if status == 0 {
        Err(lock_error())
    } else {
        Ok(())
    }
}

fn lock_error() -> ArtifactError {
    let error = io_error();
    if error.raw_os_error() == Some(ERROR_LOCK_VIOLATION) {
        ArtifactError::new("unavailable", "The private artifact store lock is busy.").retryable()
    } else {
        map_io(error)
    }
}

struct StoreLock<'a> {
    handle: Handle,
    _guard: MutexGuard<'a, ()>,
}

impl Drop for StoreLock<'_> {
    fn drop(&mut self) {
        let mut overlapped = Overlapped {
            internal: 0,
            internal_high: 0,
            offset: 0,
            offset_high: 0,
            event: std::ptr::null_mut(),
        };
        let _ = unsafe { UnlockFileEx(self.handle, 0, u32::MAX, u32::MAX, &mut overlapped) };
    }
}

struct Ready {
    directory: File,
    payload: File,
    record: Value,
    artifact: Value,
    stamp: FileStamp,
}

#[derive(Default)]
struct Usage {
    charged_bytes: u64,
    artifacts: usize,
    staging: usize,
}

pub(super) struct StoreInner {
    root: File,
    root_key: (u64, u64),
    lock_file: StdFile,
    lock: Mutex<()>,
    clock: Arc<dyn Clock>,
}

impl StoreInner {
    pub(super) fn open(
        bridge_directory: &Path,
        scope: &VerifiedScope,
        _config: &StoreConfig,
        clock: Arc<dyn Clock>,
    ) -> Result<Self, ArtifactError> {
        let bridge = open_or_create_bridge(bridge_directory)?;
        let instances = open_child_directory(&bridge, "instances", true).map_err(map_io)?;
        let instance =
            open_child_directory(&instances, &scope.instance_id, true).map_err(map_io)?;
        let root = open_child_directory(&instance, "artifacts-v1", true).map_err(map_io)?;
        let root_key = (root.id.volume, root.id.index);
        let lock_file = open_lock_file(&root)?;
        Ok(Self {
            root,
            root_key,
            lock_file,
            lock: Mutex::new(()),
            clock,
        })
    }

    fn lock(&self) -> Result<StoreLock<'_>, ArtifactError> {
        self.lock_with(0)
    }

    fn lock_with(&self, flags: Dword) -> Result<StoreLock<'_>, ArtifactError> {
        let guard = if flags & LOCKFILE_FAIL_IMMEDIATELY != 0 {
            match self.lock.try_lock() {
                Ok(guard) => guard,
                Err(std::sync::TryLockError::Poisoned(poisoned)) => poisoned.into_inner(),
                Err(std::sync::TryLockError::WouldBlock) => {
                    return Err(ArtifactError::new(
                        "unavailable",
                        "The private artifact store lock is busy.",
                    ));
                }
            }
        } else {
            self.lock
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
        };
        let handle = self.lock_file.as_raw_handle();
        let mut overlapped = Overlapped {
            internal: 0,
            internal_high: 0,
            offset: 0,
            offset_high: 0,
            event: std::ptr::null_mut(),
        };
        let status = unsafe {
            LockFileEx(
                handle,
                LOCKFILE_EXCLUSIVE_LOCK | flags,
                0,
                u32::MAX,
                u32::MAX,
                &mut overlapped,
            )
        };
        if status == 0 {
            return Err(lock_error());
        }
        let lock = StoreLock {
            handle,
            _guard: guard,
        };
        verify_private_acl(self.root.file.as_raw_handle()).map_err(map_io)?;
        check_lock_binding(&self.root, LOCK_NAME, &self.lock_file)?;
        self.observe_utc()?;
        Ok(lock)
    }

    fn try_lock(&self) -> Result<StoreLock<'_>, ArtifactError> {
        self.lock_with(LOCKFILE_FAIL_IMMEDIATELY)
    }

    fn observe_utc(&self) -> Result<u64, ArtifactError> {
        let persisted = read_clock_watermark(&self.root)?;
        let now_unix = self.clock.now_unix_ms().min(MAX_SAFE_INTEGER);
        let now_mono = self.clock.now_monotonic_ms();
        let mut states = utc_states()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let state = states.entry(self.root_key).or_insert(UtcState {
            watermark: 0,
            anchor_mono: now_mono,
        });
        let elapsed = now_mono.saturating_sub(state.anchor_mono);
        let candidate = now_unix
            .max(persisted)
            .max(state.watermark.saturating_add(elapsed))
            .min(MAX_SAFE_INTEGER);
        if candidate > persisted {
            write_clock_watermark(&self.root, candidate)?;
        }
        state.watermark = candidate;
        state.anchor_mono = now_mono;
        Ok(candidate)
    }

    fn effective_utc(&self) -> u64 {
        utc_states()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .get(&self.root_key)
            .map(|state| state.watermark)
            .unwrap_or(0)
    }

    fn artifact_window(
        &self,
        store: &ArtifactStore,
        artifact: &Value,
    ) -> Result<MonoWindow, ArtifactError> {
        let created = artifact_created(artifact)?;
        let retention_utc = safe_add(created, store.config.retention_ms)?;
        let hardcap_utc = safe_add(created, store.config.hard_lease_cap_ms)?;
        Ok(MonoWindow {
            retention: self.monotonic_deadline(retention_utc),
            hardcap: self.monotonic_deadline(hardcap_utc),
        })
    }

    // The record is read under the store lock. Using its current expiry and
    // the shared watermark avoids stale process-local lease decisions after
    // another MCP instance renews a lease.
    fn monotonic_deadline(&self, deadline: u64) -> u64 {
        let states = utc_states()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let state = states[&self.root_key];
        state
            .anchor_mono
            .saturating_add(deadline.saturating_sub(state.watermark))
    }

    pub(super) fn open_artifact(
        &self,
        store: &ArtifactStore,
        artifact_id: &str,
    ) -> Result<Value, ArtifactError> {
        let _lock = self.lock()?;
        let ready = self.load_ready(store, artifact_id)?;
        self.check_new_lease_allowed(store, &ready)?;
        if !self.verify_ready(&ready)? {
            drop(ready);
            self.retire_locked(store, artifact_id, RetireReason::Corrupt)?;
            return Err(ArtifactError::corrupt(
                "Private artifact integrity check failed.",
            ));
        }
        self.grant_lease(store, ready)
    }

    pub(super) fn renew_artifact(
        &self,
        store: &ArtifactStore,
        artifact_id: &str,
        lease_id: &str,
    ) -> Result<Value, ArtifactError> {
        let _lock = self.lock()?;
        let ready = self.load_ready(store, artifact_id)?;
        let window = self.artifact_window(store, &ready.artifact)?;
        let now_mono = store.clock.now_monotonic_ms();
        let effective = self.effective_utc();
        let created = artifact_created(&ready.artifact)?;
        let hard_cap_utc = safe_add(created, store.config.hard_lease_cap_ms)?;
        let mut leases = leases_from_record(&ready.record)?;
        let Some(index) = leases
            .iter()
            .position(|lease| lease.get("lease_id").and_then(Value::as_str) == Some(lease_id))
        else {
            return Err(ArtifactError::unavailable());
        };
        if leases[index].get("released").and_then(Value::as_bool) != Some(false) {
            return Err(ArtifactError::unavailable());
        }
        let expires_utc = leases[index]
            .get("expires_unix_ms")
            .and_then(Value::as_u64)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact lease."))?;
        let expires_mono = self.monotonic_deadline(expires_utc);
        if now_mono >= expires_mono || now_mono >= window.hardcap {
            return Err(ArtifactError::unavailable());
        }
        let next_mono = now_mono
            .saturating_add(store.config.lease_ms)
            .min(window.hardcap);
        if next_mono <= now_mono {
            return Err(ArtifactError::unavailable());
        }
        let next_utc = effective
            .saturating_add(store.config.lease_ms)
            .min(hard_cap_utc)
            .max(effective);
        leases[index]["expires_unix_ms"] = json!(next_utc);
        write_ready_record(&ready.directory, &ready.artifact, &leases)?;
        Ok(json!({
            "lease_id": lease_id,
            "lease_expires_unix_ms": next_utc,
        }))
    }

    pub(super) fn read_artifact(
        &self,
        store: &ArtifactStore,
        artifact_id: &str,
        lease_id: &str,
        offset_bytes: u64,
        limit_bytes: u32,
    ) -> Result<Value, ArtifactError> {
        let _lock = self.lock()?;
        let ready = {
            let ready = self.load_ready(store, artifact_id)?;
            let window = self.artifact_window(store, &ready.artifact)?;
            let now_mono = store.clock.now_monotonic_ms();
            let leases = leases_from_record(&ready.record)?;
            let Some(lease) = leases
                .iter()
                .find(|lease| lease.get("lease_id").and_then(Value::as_str) == Some(lease_id))
            else {
                return Err(ArtifactError::unavailable());
            };
            if lease.get("released").and_then(Value::as_bool) != Some(false) {
                return Err(ArtifactError::unavailable());
            }
            let expires_utc = lease
                .get("expires_unix_ms")
                .and_then(Value::as_u64)
                .ok_or_else(|| ArtifactError::corrupt("Malformed artifact lease."))?;
            let expires_mono = self.monotonic_deadline(expires_utc);
            if now_mono >= expires_mono || now_mono >= window.hardcap {
                return Err(ArtifactError::unavailable());
            }
            ready
        };

        if !self.verify_ready(&ready)? {
            drop(ready);
            self.retire_locked(store, artifact_id, RetireReason::Corrupt)?;
            return Err(ArtifactError::corrupt(
                "Private artifact integrity check failed.",
            ));
        }

        let total = ready
            .artifact
            .get("byte_count")
            .and_then(Value::as_u64)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact record."))?;
        if offset_bytes > total {
            return Err(ArtifactError::range());
        }
        let length = u64::from(limit_bytes).min(total - offset_bytes);
        let mut buffer = vec![0u8; length as usize];
        if length > 0 {
            ready
                .payload
                .read_exact_at(&mut buffer, offset_bytes)
                .map_err(|_| ArtifactError::io())?;
        }
        let after =
            file_stamp(&ready.payload.file, ready.payload.id).map_err(|_| ArtifactError::io())?;
        if after != ready.stamp {
            drop(ready);
            self.retire_locked(store, artifact_id, RetireReason::Corrupt)?;
            return Err(ArtifactError::corrupt(
                "Private artifact changed during the read.",
            ));
        }
        let eof = offset_bytes + length == total;
        Ok(json!({
            "artifact_id": artifact_id,
            "offset_bytes": offset_bytes,
            "total_bytes": total,
            "data_hex": hex_lower(&buffer),
            "eof": eof,
        }))
    }

    pub(super) fn release_artifact(
        &self,
        store: &ArtifactStore,
        artifact_id: &str,
        lease_id: &str,
    ) -> Result<Value, ArtifactError> {
        let _lock = self.lock()?;
        let ready = self.load_ready(store, artifact_id)?;
        let mut leases = leases_from_record(&ready.record)?;
        let Some(index) = leases
            .iter()
            .position(|lease| lease.get("lease_id").and_then(Value::as_str) == Some(lease_id))
        else {
            return Err(ArtifactError::unavailable());
        };
        if leases[index].get("released").and_then(Value::as_bool) == Some(true) {
            return Ok(json!({"released": true}));
        }
        leases[index]["released"] = json!(true);
        let now_mono = store.clock.now_monotonic_ms();
        self.prune_expired_leases_at(&mut leases, now_mono);
        prune_released_leases(&mut leases, store.config.max_leases_per_artifact);
        write_ready_record(&ready.directory, &ready.artifact, &leases)?;
        Ok(json!({"released": true}))
    }

    fn check_new_lease_allowed(
        &self,
        store: &ArtifactStore,
        ready: &Ready,
    ) -> Result<(), ArtifactError> {
        let window = self.artifact_window(store, &ready.artifact)?;
        let now = store.clock.now_monotonic_ms();
        if now >= window.retention || now >= window.hardcap {
            return Err(ArtifactError::unavailable());
        }
        Ok(())
    }

    fn grant_lease(&self, store: &ArtifactStore, ready: Ready) -> Result<Value, ArtifactError> {
        let window = self.artifact_window(store, &ready.artifact)?;
        let now_mono = store.clock.now_monotonic_ms();
        if now_mono >= window.retention || now_mono >= window.hardcap {
            return Err(ArtifactError::unavailable());
        }
        let effective = self.effective_utc();
        let created = artifact_created(&ready.artifact)?;
        let hard_cap_utc = safe_add(created, store.config.hard_lease_cap_ms)?;
        let mut leases = leases_from_record(&ready.record)?;
        let active = leases
            .iter()
            .filter(|lease| {
                if lease.get("released").and_then(Value::as_bool) != Some(false) {
                    return false;
                }
                let Some(utc) = lease.get("expires_unix_ms").and_then(Value::as_u64) else {
                    return false;
                };
                self.monotonic_deadline(utc) > now_mono
            })
            .count();
        if active >= store.config.max_leases_per_artifact {
            return Err(ArtifactError::quota(
                "Artifact already has the maximum number of open leases.",
            ));
        }
        let expires_mono = now_mono
            .saturating_add(store.config.lease_ms)
            .min(window.hardcap);
        if expires_mono <= now_mono {
            return Err(ArtifactError::unavailable());
        }
        let expires_utc = effective
            .saturating_add(store.config.lease_ms)
            .min(hard_cap_utc)
            .max(effective);
        self.prune_expired_leases_at(&mut leases, now_mono);
        let mut lease_id = None;
        for _ in 0..ID_ATTEMPTS {
            let candidate = random_id("lease1_")?;
            if !leases.iter().any(|lease| {
                lease.get("lease_id").and_then(Value::as_str) == Some(candidate.as_str())
            }) {
                lease_id = Some(candidate);
                break;
            }
        }
        let lease_id = lease_id.ok_or_else(|| ArtifactError::io())?;
        leases.push(json!({
            "lease_id": lease_id,
            "expires_unix_ms": expires_utc,
            "released": false,
        }));
        write_ready_record(&ready.directory, &ready.artifact, &leases)?;
        Ok(json!({
            "artifact": ready.artifact,
            "lease_id": lease_id,
            "lease_expires_unix_ms": expires_utc,
        }))
    }

    fn prune_expired_leases_at(&self, leases: &mut Vec<Value>, now_mono: u64) {
        leases.retain(|lease| {
            if lease.get("released").and_then(Value::as_bool) == Some(true) {
                return true;
            }
            let Some(utc) = lease.get("expires_unix_ms").and_then(Value::as_u64) else {
                return false;
            };
            self.monotonic_deadline(utc) > now_mono
        });
    }

    pub(super) fn begin_staging(
        &self,
        store: &ArtifactStore,
        owner: &Owner,
        reserved_bytes: u64,
    ) -> Result<StagingInner<'_>, ArtifactError> {
        let _lock = self.lock()?;
        let mut report = SweepReport::default();
        self.sweep_locked(store, &mut report, false)?;
        let usage = self.usage_locked()?;
        if usage.staging >= store.config.max_active_producers {
            return Err(ArtifactError::quota("Artifact producer slots are full."));
        }
        if usage.artifacts >= store.config.max_artifacts {
            return Err(ArtifactError::quota(
                "Artifact count limit reached for this instance.",
            ));
        }
        let charged = usage
            .charged_bytes
            .checked_add(reserved_bytes)
            .ok_or_else(|| ArtifactError::quota("Artifact quota overflow."))?;
        if charged > store.config.instance_capacity_bytes {
            return Err(ArtifactError::quota(
                "Artifact storage quota would be exceeded.",
            ));
        }

        let now = self.effective_utc();
        let mut staging_directory = None;
        for _ in 0..ID_ATTEMPTS {
            let candidate = random_id("art1_")?;
            match create_child_directory_new(&self.root, &candidate, true) {
                Ok(directory) => {
                    staging_directory = Some((candidate, directory));
                    break;
                }
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(error) => return Err(map_io(error)),
            }
        }
        let (artifact_id, directory) = staging_directory.ok_or_else(ArtifactError::io)?;
        let result = (|| {
            let file = create_private_file(&directory, PAYLOAD_PART)?;
            let record = json!({
                "version": 1,
                "state": "staging",
                "artifact_id": artifact_id.clone(),
                "owner": owner.to_value(),
                "created_unix_ms": now,
                "reserved_bytes": reserved_bytes,
            });
            write_record_atomic(&directory, &record)?;
            sync_directory(&directory)?;
            Ok(StagingInner {
                artifact_id: artifact_id.clone(),
                owner: owner.clone(),
                file,
                _marker: std::marker::PhantomData,
            })
        })();
        if result.is_err() {
            let _ = remove_artifact_directory(&self.root, &artifact_id);
        }
        result
    }

    pub(super) fn finish_staging(
        &self,
        store: &ArtifactStore,
        artifact_id: &str,
        owner: &Owner,
        reserved_bytes: u64,
        written: u64,
        file: StdFile,
        format: Value,
    ) -> Result<Value, ArtifactError> {
        let _lock = self.lock()?;
        let directory = self.open_artifact_directory(artifact_id)?;
        let Some(record) = read_record(&directory)? else {
            return Err(ArtifactError::new(
                "cancelled",
                "Artifact staging record is no longer present.",
            ));
        };
        if record.get("state").and_then(Value::as_str) != Some("staging") {
            return Err(ArtifactError::new(
                "cancelled",
                "Artifact staging was retired before commit.",
            ));
        }
        if record.get("artifact_id").and_then(Value::as_str) != Some(artifact_id) {
            return Err(ArtifactError::corrupt("Malformed staging record."));
        }
        let recorded_owner = record
            .get("owner")
            .and_then(Owner::from_value)
            .ok_or_else(|| ArtifactError::corrupt("Malformed staging owner."))?;
        if recorded_owner != *owner {
            return Err(ArtifactError::unavailable());
        }
        let created = record
            .get("created_unix_ms")
            .and_then(Value::as_u64)
            .ok_or_else(|| ArtifactError::corrupt("Malformed staging timestamp."))?;
        let now = self.effective_utc();
        if now >= safe_add(created, store.config.staging_ttl_ms)? {
            return Err(ArtifactError::new(
                "deadline",
                "Artifact staging deadline has elapsed.",
            ));
        }
        if record.get("reserved_bytes").and_then(Value::as_u64) != Some(reserved_bytes) {
            return Err(ArtifactError::corrupt("Malformed staging reservation."));
        }

        file.sync_all().map_err(|_| ArtifactError::io())?;
        let metadata = file.metadata().map_err(|_| ArtifactError::io())?;
        if !metadata.is_file()
            || metadata.file_size() != written
            || written > reserved_bytes
            || written > store.config.max_payload_bytes
            || metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
        {
            return Err(ArtifactError::limit(
                "Staged artifact length does not match its reservation.",
            ));
        }
        let staged = File {
            id: file_id(file.as_raw_handle()).map_err(map_io)?,
            file,
        };
        verify_private_file(&staged, true).map_err(|_| ArtifactError::denied())?;
        check_inspected_file(&directory, PAYLOAD_PART, &staged.stamp()?)?;
        let sha256 = hash_file(&staged, written)?;
        let created_unix_ms = now;
        let expires_unix_ms = safe_add(created_unix_ms, store.config.retention_ms)?;
        let artifact = json!({
            "version": 1,
            "artifact_id": artifact_id,
            "owner": owner.to_value(),
            "created_unix_ms": created_unix_ms,
            "expires_unix_ms": expires_unix_ms,
            "byte_count": written,
            "sha256": sha256,
            "format": format,
        });
        if !artifact_schema().is_valid(&artifact) {
            return Err(ArtifactError::invalid(
                "Artifact metadata or format does not match the planned schema.",
            ));
        }

        // Same-directory atomic rename is the payload visibility point; the
        // ready manifest written below is the record visibility point.  The
        // store itself never writes these bytes again and every later access
        // revalidates identity and digest.
        #[cfg(test)]
        mutation_tests::before_mutation("staging", PAYLOAD_PART);
        rename_handle(&directory, &staged.file, PAYLOAD_NAME, false).map_err(map_io)?;
        sync_directory(&directory)?;
        // A failed post-publication flush can leave a visible ready record.
        // Drop cleanup removes a staging record but preserves ready payloads.
        write_ready_record(&directory, &artifact, &[])?;
        let _ = self.collect_commit_residue(artifact_id, owner, directory);
        Ok(artifact)
    }

    pub(super) fn commit_staged(
        &self,
        store: &ArtifactStore,
        owner: &Owner,
        artifact_id: &str,
    ) -> Result<Value, ArtifactError> {
        let _lock = self.lock()?;
        let directory = self.open_artifact_directory(artifact_id)?;
        if let Some(record) = read_record(&directory)? {
            match record.get("state").and_then(Value::as_str) {
                Some("ready") => {
                    let ready = self.load_ready(store, artifact_id)?;
                    let committed_owner =
                        ready
                            .artifact
                            .get("owner")
                            .and_then(Owner::from_value)
                            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact owner."))?;
                    if committed_owner != *owner {
                        return Err(ArtifactError::unavailable());
                    }
                    let verified = self.verify_ready(&ready)?;
                    if !verified {
                        drop(ready);
                        let _ = self.retire_locked(store, artifact_id, RetireReason::Corrupt)?;
                        return Err(ArtifactError::corrupt(
                            "Private artifact integrity check failed.",
                        ));
                    }
                    let artifact = ready.artifact.clone();
                    drop(ready);
                    let _ = self.collect_commit_residue(artifact_id, owner, directory);
                    Ok(artifact)
                }
                Some("retired") => Err(ArtifactError::unavailable()),
                Some("staging") => Err(ArtifactError::new(
                    "unavailable",
                    "Artifact staging has not been published by its writer.",
                )),
                _ => Err(ArtifactError::corrupt(
                    "Malformed private artifact journal.",
                )),
            }
        } else {
            let staged = read_staged(&directory).map_err(ArtifactError::keep_staging)?;
            let reservation = read_reservation(&directory).map_err(ArtifactError::keep_staging)?;
            let staged_manifest = staged
                .as_ref()
                .map(|record| producer_manifest(record, artifact_id, true))
                .transpose()?;
            let reserved_manifest = reservation
                .as_ref()
                .map(|record| producer_manifest(record, artifact_id, false))
                .transpose()?;
            let Some(manifest) = reserved_manifest.as_ref().or(staged_manifest.as_ref()) else {
                return Err(ArtifactError::unavailable());
            };
            if let (Some(staged), Some(reserved)) = (&staged_manifest, &reserved_manifest)
                && (staged.owner != reserved.owner
                    || staged.reserved != reserved.reserved
                    || staged.format != reserved.format
                    || (staged
                        .byte_count
                        .zip(reserved.byte_count)
                        .is_some_and(|(a, b)| a != b))
                    || (staged
                        .digest
                        .zip(reserved.digest)
                        .is_some_and(|(a, b)| a != b)))
            {
                return Err(ArtifactError::corrupt(
                    "The staged artifact and reservation disagree.",
                )
                .keep_staging());
            }
            if manifest.owner != *owner {
                return Err(ArtifactError::unavailable().keep_staging());
            }
            let reserved = manifest.reserved;
            let byte_count = manifest
                .byte_count
                .or(staged_manifest
                    .as_ref()
                    .and_then(|staged| staged.byte_count))
                .unwrap_or(reserved);
            if reserved > store.config.max_payload_bytes
                || byte_count > reserved
                || byte_count > store.config.max_payload_bytes
            {
                return Err(ArtifactError::limit(
                    "Staged artifact exceeds its reservation or the managed limit.",
                ));
            }
            let now = self.effective_utc();
            if now >= safe_add(manifest.created, store.config.staging_ttl_ms)? {
                return Err(ArtifactError::new(
                    "deadline",
                    "Artifact staging deadline has elapsed.",
                ));
            }
            let usage = self.usage_excluding_locked(Some(artifact_id))?;
            if usage.artifacts.saturating_add(1) > store.config.max_artifacts {
                return Err(ArtifactError::quota(
                    "Artifact count limit would be exceeded by commit.",
                ));
            }
            let charged = usage
                .charged_bytes
                .checked_add(byte_count)
                .ok_or_else(|| ArtifactError::quota("Artifact quota overflow."))?;
            if charged > store.config.instance_capacity_bytes {
                return Err(ArtifactError::quota(
                    "Artifact storage quota would be exceeded by commit.",
                ));
            }
            if let Some(expected) = &staged {
                sync_regular_json(&directory, STAGED_NAME, MAX_RECORD_BYTES, |value| {
                    value == expected
                })
                .map_err(ArtifactError::keep_staging)?;
            }
            if let Some(expected) = &reservation {
                sync_regular_json(&directory, RESERVATION_NAME, MAX_RECORD_BYTES, |value| {
                    value == expected
                })
                .map_err(ArtifactError::keep_staging)?;
            }
            sync_directory(&directory)?;
            let payload = open_stable_file(&directory, PAYLOAD_NAME, Some(byte_count), true)
                .map_err(payload_error)?;
            payload.sync_all().map_err(map_io)?;
            let sha256 = hash_file(&payload, byte_count)?;
            let expected_sha = manifest
                .digest
                .or(staged_manifest.as_ref().and_then(|staged| staged.digest));
            if expected_sha.is_some_and(|expected| expected != sha256) {
                return Err(ArtifactError::new(
                    "source_changed",
                    "Staged artifact digest does not match its producer descriptor.",
                ));
            }
            let artifact = json!({
                "version": 1,
                "artifact_id": artifact_id,
                "owner": owner.to_value(),
                "created_unix_ms": now,
                "expires_unix_ms": safe_add(now, store.config.retention_ms)?,
                "byte_count": byte_count,
                "sha256": sha256,
                "format": manifest.format,
            });
            if !artifact_schema().is_valid(&artifact) {
                return Err(ArtifactError::corrupt(
                    "Staged artifact metadata does not match the planned schema.",
                )
                .keep_staging());
            }
            write_ready_record(&directory, &artifact, &[])?;
            let _ = self.collect_commit_residue(artifact_id, owner, directory);
            Ok(artifact)
        }
    }

    fn collect_commit_residue(
        &self,
        artifact_id: &str,
        owner: &Owner,
        directory: File,
    ) -> Result<(), ArtifactError> {
        let inventory = artifact_cleanup_inventory(&self.root, artifact_id, directory)?;
        if read_cleanup_owner(&inventory.directory, artifact_id)?.as_ref() != Some(owner) {
            return Err(ArtifactError::unavailable());
        }
        inventory.check_complete()?;
        for name in COMMIT_RESIDUE {
            if inventory.entries.contains_key(name) {
                inventory.unlink(name)?;
            }
        }
        Ok(())
    }

    pub(super) fn cleanup_staging(
        &self,
        store: &ArtifactStore,
        owner: &Owner,
        artifact_id: &str,
        _terminal_reason: RetireReason,
    ) -> Result<bool, ArtifactError> {
        let _lock = self.lock()?;
        self.cleanup_staging_locked(store, owner, artifact_id)
    }

    fn cleanup_staging_locked(
        &self,
        _store: &ArtifactStore,
        owner: &Owner,
        artifact_id: &str,
    ) -> Result<bool, ArtifactError> {
        let Ok(directory) = self.open_artifact_directory(artifact_id) else {
            return Ok(false);
        };
        let Ok(inventory) = artifact_cleanup_inventory(&self.root, artifact_id, directory) else {
            return Ok(false);
        };
        let directory = &inventory.directory;
        if let Some(record) = read_record(directory)?
            && record.get("state").and_then(Value::as_str) != Some("staging")
        {
            return Ok(false);
        }
        if read_cleanup_owner(directory, artifact_id)?.is_some_and(|recorded| recorded != *owner) {
            return Err(ArtifactError::unavailable());
        }
        remove_artifact_inventory(&inventory)
    }

    pub(super) fn committed_artifact(
        &self,
        store: &ArtifactStore,
        owner: &Owner,
        artifact_id: &str,
    ) -> Result<Value, ArtifactError> {
        let _lock = self.lock()?;
        let ready = self.load_ready(store, artifact_id)?;
        if Owner::from_value(&ready.artifact["owner"]).as_ref() != Some(owner) {
            return Err(ArtifactError::unavailable());
        }
        if !self.verify_ready(&ready)? {
            return Err(ArtifactError::corrupt(
                "Committed artifact payload digest disagrees with its descriptor.",
            ));
        }
        Ok(ready.artifact)
    }

    pub(super) fn abort_staging(
        &self,
        store: &ArtifactStore,
        artifact_id: &str,
    ) -> Result<(), ArtifactError> {
        let _lock = self.lock()?;
        let Ok(directory) = self.open_artifact_directory(artifact_id) else {
            return Ok(());
        };
        match read_record(&directory)? {
            None => {}
            Some(record) => match record.get("state").and_then(Value::as_str) {
                Some("staging") => {
                    let inventory = artifact_cleanup_inventory(&self.root, artifact_id, directory)?;
                    let owner = read_cleanup_owner(&inventory.directory, artifact_id)?
                        .ok_or_else(|| ArtifactError::corrupt("Missing staging owner."))?;
                    if !owner.in_scope(&store.scope) {
                        return Err(ArtifactError::unavailable());
                    }
                    remove_artifact_inventory(&inventory)?;
                }
                Some("ready") | Some("retired") => {}
                _ => {
                    return Err(ArtifactError::corrupt(
                        "Malformed private artifact journal.",
                    ));
                }
            },
        }
        Ok(())
    }

    pub(super) fn retire_artifact(
        &self,
        store: &ArtifactStore,
        artifact_id: &str,
        reason: RetireReason,
    ) -> Result<(), ArtifactError> {
        let _lock = self.lock()?;
        self.retire_locked(store, artifact_id, reason)?;
        Ok(())
    }

    fn retire_locked(
        &self,
        store: &ArtifactStore,
        artifact_id: &str,
        reason: RetireReason,
    ) -> Result<bool, ArtifactError> {
        self.retire_owned_locked(store, artifact_id, reason, None)
    }

    fn retire_owned_locked(
        &self,
        store: &ArtifactStore,
        artifact_id: &str,
        reason: RetireReason,
        expected_owner: Option<&Owner>,
    ) -> Result<bool, ArtifactError> {
        let Ok(directory) = self.open_artifact_directory(artifact_id) else {
            return Ok(false);
        };
        let Ok(inventory) = artifact_cleanup_inventory(&self.root, artifact_id, directory) else {
            return Ok(false);
        };
        let directory = &inventory.directory;
        let Some(owner) = read_cleanup_owner(directory, artifact_id)? else {
            return Ok(false);
        };
        if owner.instance_id != store.scope.instance_id
            || expected_owner.is_some_and(|expected| expected != &owner)
        {
            return Err(ArtifactError::unavailable());
        }
        let record = read_record(directory)?;
        match record.as_ref().and_then(|record| record["state"].as_str()) {
            None | Some("staging") => remove_artifact_inventory(&inventory),
            Some("ready") => {
                leases_from_record(record.as_ref().expect("ready record"))?;
                inventory.check_complete()?;
                let retired = json!({
                    "version": 1,
                    "state": "retired",
                    "artifact_id": artifact_id,
                    "owner": owner.to_value(),
                    "retired_unix_ms": self.effective_utc(),
                    "reason": reason.as_str(),
                });
                write_record_atomic(directory, &retired)?;
                for name in inventory.entries.keys() {
                    if !matches!(name.as_str(), RECORD_NAME | RECORD_TEMP) {
                        inventory.unlink(name)?;
                    }
                }
                Ok(true)
            }
            Some("retired") => Ok(true),
            _ => Err(ArtifactError::corrupt(
                "Malformed private artifact journal.",
            )),
        }
    }

    pub(super) fn invalidate(
        &self,
        store: &ArtifactStore,
        project_id: Option<&str>,
        session_id: Option<&str>,
        reason: RetireReason,
    ) -> Result<SweepReport, ArtifactError> {
        let _lock = self.lock()?;
        let mut report = SweepReport::default();
        let names = list_directory(&self.root)?;
        for name in names {
            let name = String::from_utf8_lossy(&name).into_owned();
            if !valid_artifact_id(&name) {
                continue;
            }
            report.inspected += 1;
            let Ok(directory) = self.open_artifact_directory(&name) else {
                report.quarantined.push(name);
                continue;
            };
            let record = read_record(&directory)?;
            let staged = if record.is_none() {
                read_staged(&directory)?
            } else {
                None
            };
            if record.is_none() && staged.is_none() {
                continue;
            }
            let manifest = record.as_ref().or(staged.as_ref()).expect("manifest");
            let Some(owner) = artifact_manifest_owner(manifest, &name).filter(|owner| {
                owner.instance_id == store.scope.instance_id
                    && project_id.is_none_or(|value| owner.project_id == value)
                    && session_id.is_none_or(|value| owner.session_id == value)
            }) else {
                continue;
            };
            let state = record
                .as_ref()
                .and_then(|record| record.get("state"))
                .and_then(Value::as_str)
                .unwrap_or("staging");
            match Some(state) {
                Some("staging") => {
                    drop(directory);
                    if self.retire_owned_locked(store, &name, reason, Some(&owner))? {
                        report.removed += 1;
                    } else {
                        report.deferred += 1;
                    }
                }
                Some("ready") => {
                    drop(directory);
                    if self.retire_owned_locked(store, &name, reason, Some(&owner))? {
                        report.retired += 1;
                    } else {
                        report.deferred += 1;
                    }
                }
                Some("retired") => {}
                _ => report.quarantined.push(name),
            }
        }
        Ok(report)
    }

    pub(super) fn sweep(
        &self,
        store: &ArtifactStore,
        verify_hashes: bool,
    ) -> Result<SweepReport, ArtifactError> {
        let _lock = self.lock()?;
        let mut report = SweepReport::default();
        self.sweep_locked(store, &mut report, verify_hashes)?;
        Ok(report)
    }

    fn sweep_locked(
        &self,
        store: &ArtifactStore,
        report: &mut SweepReport,
        verify_hashes: bool,
    ) -> Result<(), ArtifactError> {
        let utc_now = self.effective_utc();
        let names = list_directory(&self.root)?;
        for name in names {
            if matches!(
                name.as_slice(),
                b"instance.lock" | b"clock.json" | b"clock.json.tmp"
            ) {
                continue;
            }
            let name_string = String::from_utf8_lossy(&name).into_owned();
            if !valid_artifact_id(&name_string) {
                report.quarantined.push(name_string);
                continue;
            }
            report.inspected += 1;
            let directory = match self.open_artifact_directory(&name_string) {
                Ok(directory) => directory,
                Err(_) => {
                    report.quarantined.push(name_string);
                    continue;
                }
            };
            let record = match read_record(&directory) {
                Ok(record) => record,
                Err(_) => {
                    drop(directory);
                    report.quarantined.push(name_string);
                    continue;
                }
            };
            let staged = if record.is_none() {
                match read_staging_manifest(&directory) {
                    Ok(staged) => staged,
                    Err(_) => {
                        drop(directory);
                        report.quarantined.push(name_string);
                        continue;
                    }
                }
            } else {
                None
            };
            if record.is_none() && staged.is_none() {
                drop(directory);
                report.deferred += 1;
                report.pending_cleanup.push(name_string);
                continue;
            }
            let manifest = record.as_ref().or(staged.as_ref()).expect("manifest");
            let state = record
                .as_ref()
                .and_then(|record| record.get("state"))
                .and_then(Value::as_str)
                .unwrap_or("staging");
            match Some(state) {
                Some("staging") => {
                    let owner = record_owner(manifest);
                    let Some(owner) = owner else {
                        report.quarantined.push(name_string);
                        continue;
                    };
                    let created = manifest.get("created_unix_ms").and_then(Value::as_u64);
                    let expired = created
                        .and_then(|created| safe_add(created, store.config.staging_ttl_ms).ok())
                        .is_some_and(|deadline| utc_now >= deadline);
                    if owner.session_id != store.scope.session_id || expired {
                        report.deferred += 1;
                        report.pending_cleanup.push(name_string);
                    }
                }
                Some("ready") => {
                    let artifact = match record.as_ref().and_then(|record| record.get("artifact")) {
                        Some(artifact) => artifact.clone(),
                        None => {
                            report.quarantined.push(name_string);
                            continue;
                        }
                    };
                    let artifact_id = artifact
                        .get("artifact_id")
                        .and_then(Value::as_str)
                        .unwrap_or_default();
                    let owner = artifact.get("owner").and_then(Owner::from_value);
                    let valid = artifact_id == name_string
                        && artifact_schema().is_valid(&artifact)
                        && owner.is_some();
                    if !valid {
                        drop(directory);
                        report.quarantined.push(name_string);
                        continue;
                    }
                    let owner = owner.unwrap();
                    if owner.instance_id != store.scope.instance_id {
                        drop(directory);
                        report.quarantined.push(name_string);
                        continue;
                    }
                    if owner.session_id != store.scope.session_id {
                        drop(directory);
                        report.deferred += 1;
                        report.pending_cleanup.push(name_string);
                        continue;
                    }
                    let byte_count = artifact
                        .get("byte_count")
                        .and_then(Value::as_u64)
                        .unwrap_or(u64::MAX);
                    let payload =
                        match open_stable_file(&directory, PAYLOAD_NAME, Some(byte_count), false) {
                            Ok(payload) => payload,
                            Err(error) if error.raw_os_error() == Some(ERROR_SHARING_VIOLATION) => {
                                report.deferred += 1;
                                report.pending_cleanup.push(name_string);
                                continue;
                            }
                            Err(_) => {
                                drop(directory);
                                if self.retire_locked(store, &name_string, RetireReason::Corrupt)? {
                                    report.retired += 1;
                                } else {
                                    report.deferred += 1;
                                }
                                continue;
                            }
                        };
                    let stamp = payload.stamp()?;
                    let ready = Ready {
                        directory,
                        payload,
                        record: record.as_ref().expect("ready record").clone(),
                        artifact: artifact.clone(),
                        stamp,
                    };
                    let verified = !verify_hashes || self.verify_ready(&ready)?;
                    if !verified {
                        drop(ready);
                        if self.retire_locked(store, &name_string, RetireReason::Corrupt)? {
                            report.retired += 1;
                        } else {
                            report.deferred += 1;
                        }
                        continue;
                    }
                    let leases = match leases_from_record(&ready.record) {
                        Ok(leases) => leases,
                        Err(_) => {
                            drop(ready);
                            report.quarantined.push(name_string);
                            continue;
                        }
                    };
                    let window = self
                        .artifact_window(store, &artifact)
                        .unwrap_or(MonoWindow {
                            retention: 0,
                            hardcap: 0,
                        });
                    let decision_mono = store.clock.now_monotonic_ms();
                    let active = decision_mono < window.hardcap
                        && leases.iter().any(|lease| {
                            if lease.get("released").and_then(Value::as_bool) != Some(false) {
                                return false;
                            }
                            let Some(expires) =
                                lease.get("expires_unix_ms").and_then(Value::as_u64)
                            else {
                                return false;
                            };
                            self.monotonic_deadline(expires) > decision_mono
                        });
                    let Ready {
                        directory, payload, ..
                    } = ready;
                    drop(payload);
                    if decision_mono >= window.retention && !active {
                        drop(directory);
                        if self.retire_locked(store, &name_string, RetireReason::Expired)? {
                            report.retired += 1;
                        } else {
                            report.deferred += 1;
                        }
                    } else if has_commit_residue(&directory)
                        && self
                            .collect_commit_residue(&name_string, &owner, directory)
                            .is_err()
                    {
                        report.deferred += 1;
                        report.pending_cleanup.push(name_string);
                    }
                }
                Some("retired") => {
                    let cleanup = (|| {
                        let inventory =
                            artifact_cleanup_inventory(&self.root, &name_string, directory)?;
                        let owner = read_cleanup_owner(&inventory.directory, &name_string)?
                            .ok_or_else(|| {
                                ArtifactError::corrupt("Retired artifact has no validated owner.")
                            })?;
                        if owner.instance_id != store.scope.instance_id {
                            return Err(ArtifactError::denied());
                        }
                        let retired = plausible_time(manifest, "retired_unix_ms", utc_now)
                            .ok_or_else(|| {
                                ArtifactError::corrupt("Invalid retired artifact timestamp.")
                            })?;
                        if utc_now >= safe_add(retired, store.config.tombstone_ms)? {
                            remove_artifact_inventory(&inventory)
                        } else {
                            inventory.check_complete()?;
                            for name in inventory.entries.keys() {
                                if name != RECORD_NAME {
                                    inventory.unlink(name)?;
                                }
                            }
                            Ok(false)
                        }
                    })();
                    match cleanup {
                        Ok(true) => report.removed += 1,
                        Ok(false) => {}
                        Err(_) => {
                            report.deferred += 1;
                            report.pending_cleanup.push(name_string);
                        }
                    }
                }
                _ => report.quarantined.push(name_string),
            }
        }
        Ok(())
    }

    fn usage_locked(&self) -> Result<Usage, ArtifactError> {
        self.usage_excluding_locked(None)
    }

    fn usage_excluding_locked(&self, skip: Option<&str>) -> Result<Usage, ArtifactError> {
        let mut usage = Usage::default();
        let names = list_directory(&self.root)?;
        for name in names {
            let name = String::from_utf8_lossy(&name).into_owned();
            if !valid_artifact_id(&name) || skip == Some(name.as_str()) {
                continue;
            }
            let Ok(directory) = self.open_artifact_directory(&name) else {
                continue;
            };
            let record = read_charge_manifest(&directory)?;
            let Some(record) = record else {
                continue;
            };
            let state = record.get("state").and_then(Value::as_str).unwrap_or(
                if record.get("reserved_bytes").is_some() {
                    "staging"
                } else {
                    ""
                },
            );
            match Some(state) {
                Some("reserving" | "reserved" | "staging") => {
                    let reserved = record
                        .get("reserved_bytes")
                        .and_then(Value::as_u64)
                        .ok_or_else(|| {
                            ArtifactError::corrupt("Malformed private artifact reservation.")
                        })?;
                    usage.staging += 1;
                    usage.artifacts += 1;
                    usage.charged_bytes = usage.charged_bytes.saturating_add(reserved);
                }
                Some("ready") => {
                    let bytes = record
                        .get("artifact")
                        .and_then(|artifact| artifact.get("byte_count"))
                        .and_then(Value::as_u64)
                        .ok_or_else(|| {
                            ArtifactError::corrupt("Malformed private artifact record.")
                        })?;
                    usage.artifacts += 1;
                    usage.charged_bytes = usage.charged_bytes.saturating_add(bytes);
                }
                Some("retired") => {}
                _ => {
                    return Err(ArtifactError::corrupt(
                        "Malformed private artifact journal state.",
                    ));
                }
            }
        }
        Ok(usage)
    }

    fn open_artifact_directory(&self, artifact_id: &str) -> Result<File, ArtifactError> {
        open_existing_child_directory(&self.root, artifact_id, true).map_err(|error| {
            match error.kind() {
                io::ErrorKind::NotFound => ArtifactError::unavailable(),
                io::ErrorKind::PermissionDenied => ArtifactError::denied(),
                _ => ArtifactError::corrupt("Artifact directory is not a private directory."),
            }
        })
    }

    fn load_ready(&self, store: &ArtifactStore, artifact_id: &str) -> Result<Ready, ArtifactError> {
        let directory = self.open_artifact_directory(artifact_id)?;
        let record = read_record(&directory)?.ok_or_else(ArtifactError::unavailable)?;
        if record.get("state").and_then(Value::as_str) != Some("ready") {
            return Err(ArtifactError::unavailable());
        }
        let artifact = record
            .get("artifact")
            .cloned()
            .ok_or_else(|| ArtifactError::corrupt("Malformed ready record."))?;
        if !artifact_schema().is_valid(&artifact) {
            return Err(ArtifactError::corrupt("Malformed artifact metadata."));
        }
        if artifact.get("artifact_id").and_then(Value::as_str) != Some(artifact_id) {
            return Err(ArtifactError::corrupt(
                "Artifact ID does not match its directory.",
            ));
        }
        let owner = artifact
            .get("owner")
            .and_then(Owner::from_value)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact owner."))?;
        if owner.instance_id != store.scope.instance_id
            || owner.session_id != store.scope.session_id
            || owner.project_id != store.scope.project_id
        {
            return Err(ArtifactError::unavailable());
        }
        let byte_count = artifact
            .get("byte_count")
            .and_then(Value::as_u64)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact size."))?;
        if byte_count > store.config.max_payload_bytes {
            return Err(ArtifactError::corrupt(
                "Artifact size exceeds the managed limit.",
            ));
        }
        let created = artifact_created(&artifact)?;
        let expires = artifact
            .get("expires_unix_ms")
            .and_then(Value::as_u64)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact expiry."))?;
        let hard_cap = safe_add(created, store.config.hard_lease_cap_ms)?;
        if expires < created || expires > hard_cap {
            return Err(ArtifactError::corrupt("Artifact expiry is out of range."));
        }
        let payload = open_stable_file(&directory, PAYLOAD_NAME, Some(byte_count), false)
            .map_err(payload_error)?;
        let stamp = payload.stamp()?;
        leases_from_record(&record)?;
        Ok(Ready {
            directory,
            payload,
            record,
            artifact,
            stamp,
        })
    }

    fn verify_ready(&self, ready: &Ready) -> Result<bool, ArtifactError> {
        let id = ready
            .artifact
            .get("artifact_id")
            .and_then(Value::as_str)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact record."))?;
        let expected = ready
            .artifact
            .get("sha256")
            .and_then(Value::as_str)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact digest."))?;
        let size = ready
            .artifact
            .get("byte_count")
            .and_then(Value::as_u64)
            .ok_or_else(|| ArtifactError::corrupt("Malformed artifact size."))?;
        record_verification_hash(id);
        let actual = hash_file(&ready.payload, size)?;
        Ok(actual == expected && ready.payload.stamp()? == ready.stamp)
    }
}

fn has_commit_residue(directory: &File) -> bool {
    list_directory(directory).is_ok_and(|names| {
        names.iter().any(|name| {
            matches!(
                name.as_slice(),
                b"payload.part" | b"staged.json" | b"reservation.json"
            )
        })
    })
}

fn plausible_time(value: &Value, field: &str, now: u64) -> Option<u64> {
    let time = value.get(field)?.as_u64()?;
    if time <= now.saturating_add(TOMBSTONE_MS) && time <= MAX_SAFE_INTEGER {
        Some(time)
    } else {
        None
    }
}

fn note_pending(report: &mut MaintenanceReport, id: String, reason: &str) {
    report.pending_reasons.insert(id.clone(), reason.to_owned());
    report.pending.push(id);
}

fn valid_job_id(value: &str, instance_id: &str) -> bool {
    value
        .strip_prefix(instance_id)
        .and_then(|rest| rest.strip_prefix('-'))
        .is_some_and(valid_hex32)
}

fn job_key(job_id: &str) -> String {
    format!("job:{job_id}")
}

fn generation_key(instance_id: &str, session_id: &str) -> String {
    format!("generation:{instance_id}:{session_id}")
}

fn instance_key(instance_id: &str) -> String {
    format!("instance:{instance_id}")
}

fn dead_tombstone_name(instance_id: &str) -> String {
    format!("{instance_id}{DEAD_TOMBSTONE_SUFFIX}")
}

fn read_dead_tombstone_record(
    instances: &File,
    instance_id: &str,
) -> Result<Option<(u64, FileStamp)>, ArtifactError> {
    let name = dead_tombstone_name(instance_id);
    let Some((bytes, stamp)) = read_regular_at(instances, &name, MAX_CONTROL_BYTES)? else {
        return Ok(None);
    };
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|_| ArtifactError::corrupt("Malformed confirmed-death tombstone."))?;
    if value.get("version").and_then(Value::as_u64) != Some(1)
        || value.get("instance_id").and_then(Value::as_str) != Some(instance_id)
    {
        return Err(ArtifactError::corrupt(
            "Malformed confirmed-death tombstone.",
        ));
    }
    value
        .get("first_observed_unix_ms")
        .and_then(Value::as_u64)
        .filter(|value| *value <= MAX_SAFE_INTEGER)
        .map(|observed| Some((observed, stamp)))
        .ok_or_else(|| ArtifactError::corrupt("Malformed confirmed-death tombstone."))
}

fn read_dead_tombstone(instances: &File, instance_id: &str) -> Result<Option<u64>, ArtifactError> {
    Ok(read_dead_tombstone_record(instances, instance_id)?.map(|(observed, _)| observed))
}

fn ensure_dead_tombstone(
    instances: &File,
    instance_id: &str,
    first_observed_unix_ms: u64,
) -> Result<u64, ArtifactError> {
    if let Some(existing) = read_dead_tombstone(instances, instance_id)? {
        return Ok(existing);
    }
    let first_observed = first_observed_unix_ms.min(MAX_SAFE_INTEGER);
    let name = dead_tombstone_name(instance_id);
    let temporary = format!("{instance_id}{DEAD_TOMBSTONE_TEMP_SUFFIX}");
    let bytes = serde_json::to_vec(&json!({
        "version": 1,
        "instance_id": instance_id,
        "first_observed_unix_ms": first_observed,
    }))
    .map_err(|_| ArtifactError::io())?;
    clear_private_temporary(instances, &temporary, MAX_CONTROL_BYTES)?;
    if let Err(error) = persist_bytes(instances, &temporary, &name, &bytes, false) {
        if error.kind() == io::ErrorKind::AlreadyExists {
            sync_directory(instances)?;
            return read_dead_tombstone(instances, instance_id)?.ok_or_else(ArtifactError::io);
        }
        return Err(map_io(error));
    }
    sync_directory(instances)?;
    Ok(first_observed)
}

fn remove_dead_tombstone(instances: &File, instance_id: &str) -> Result<(), ArtifactError> {
    if let Some((_, stamp)) = read_dead_tombstone_record(instances, instance_id)? {
        unlink_inspected_file(instances, &dead_tombstone_name(instance_id), &stamp)?;
    }
    sync_directory(instances)
}

fn collect_plain_directory(
    inventory: &CleanupInventory,
    lock: Option<StdFile>,
    report: &mut MaintenanceReport,
) -> Result<(), ArtifactError> {
    for name in inventory.entries.keys() {
        if name == LOCK_NAME && lock.is_some() {
            continue;
        }
        if is_directory_stamp(&inventory.entries[name]) {
            return Err(ArtifactError::corrupt(
                "nested directory in a settled instance data directory",
            ));
        }
        inventory.unlink(name)?;
        report.metadata_removed += 1;
    }
    if let Some(lock) = lock {
        inventory.unlink(LOCK_NAME)?;
        report.metadata_removed += 1;
        // The lock name is now delete-pending. Close the last possible
        // handle before asking Windows to remove the directory.
        drop(lock);
    }
    sync_directory(&inventory.directory)?;
    inventory.remove_directory()
}

fn cleanup_dead_instance(
    instances: &File,
    instance_id: &str,
    now_unix_ms: u64,
    report: &mut MaintenanceReport,
) -> Result<(), ArtifactError> {
    let instance = match open_existing_child_directory(instances, instance_id, true) {
        Ok(instance) => Some(instance),
        Err(error) if error.kind() == io::ErrorKind::NotFound => None,
        Err(error) => return Err(map_io(error)),
    };
    let first_observed = match read_dead_tombstone(instances, instance_id)? {
        Some(first_observed) => first_observed,
        None => ensure_dead_tombstone(instances, instance_id, now_unix_ms)?,
    };
    if first_observed
        .checked_add(TOMBSTONE_MS)
        .is_none_or(|cleanup| now_unix_ms < cleanup)
    {
        return Ok(());
    }
    let manifest_name = format!("{instance_id}.json");
    let manifest_stamp = match read_regular_at(instances, &manifest_name, MAX_CONTROL_BYTES) {
        Ok(Some((bytes, stamp))) => {
            let value: Value = serde_json::from_slice(&bytes)
                .map_err(|_| ArtifactError::corrupt("Malformed instance registry."))?;
            if value.get("instance_id").and_then(Value::as_str) != Some(instance_id) {
                return Err(ArtifactError::corrupt(
                    "Instance registry manifest does not match its name.",
                ));
            }
            check_inspected_file(instances, &manifest_name, &stamp)?;
            Some(stamp)
        }
        Ok(None) => None,
        Err(error) => return Err(error),
    };
    let Some(instance) = instance else {
        if stat_at_optional(instances, instance_id.as_bytes())?.is_some() {
            return Err(ArtifactError::denied());
        }
        if let Some(stamp) = &manifest_stamp {
            unlink_inspected_file(instances, &manifest_name, stamp)?;
            report.metadata_removed += 1;
            sync_directory(instances)?;
        }
        remove_dead_tombstone(instances, instance_id)?;
        return Ok(());
    };
    let _instance_lock = lock_instance(&instance)?;
    let instance = CleanupInventory::capture(instances, instance_id, instance)?;
    let mut directories = BTreeMap::new();
    let mut controls = Vec::new();
    let mut artifact_lock = None;
    for name in instance.entries.keys() {
        if INSTANCE_DIRECTORIES.contains(&name.as_str()) {
            let directory = instance.child(name)?;
            match name.as_str() {
                "artifacts-v1" => {
                    verify_private_acl(directory.directory.file.as_raw_handle()).map_err(map_io)?;
                    for entry in directory.entries.keys() {
                        if !ARTIFACT_ROOT_CONTROL_FILES.contains(&entry.as_str()) {
                            return Err(ArtifactError::corrupt(
                                "Artifact root still contains unsettled entries.",
                            ));
                        }
                        directory.require_regular(entry, true)?;
                    }
                    artifact_lock = directory.lock_if_present(LOCK_NAME)?;
                    if artifact_lock.is_none() && !directory.entries.is_empty() {
                        return Err(ArtifactError::corrupt(
                            "Artifact controls are present without their instance lock.",
                        ));
                    }
                }
                _ if directory.entries.is_empty() => {}
                _ => {
                    // Jobs, requests, worker journals, edit requests, native
                    // scripts, callbacks and render residue need their own
                    // terminal proofs.  Without the POSIX maintenance logic
                    // this Windows backend pins the whole instance instead of
                    // deleting records from generic death evidence alone.
                    return Err(ArtifactError::corrupt(
                        "Non-artifact instance data requires subsystem terminal proofs; instance pinned.",
                    ));
                }
            }
            directories.insert(name.clone(), directory);
        } else if INSTANCE_CONTROL_FILES.contains(&name.as_str()) {
            instance.require_regular(name, true)?;
            controls.push(name.clone());
        } else {
            return Err(ArtifactError::corrupt(
                "Unknown instance entry pins cleanup.",
            ));
        }
    }
    instance.check_complete()?;
    for directory in directories.values() {
        directory.check_complete()?;
    }
    for (name, directory) in &directories {
        let lock = if name == "artifacts-v1" {
            artifact_lock.take()
        } else {
            None
        };
        collect_plain_directory(directory, lock, report)?;
    }
    // Directory deletion is delete-pending until every handle captured by the
    // inventory closes; release them before deleting the parent instance.
    drop(directories);
    for name in controls {
        instance.unlink(&name)?;
    }
    // Close the maintenance lock handle before deleting the now-empty
    // instance directory.  Windows keeps an unlinked lock file delete-pending
    // until its handle closes, which would otherwise make the directory look
    // non-empty.
    drop(_instance_lock);
    instance.remove_directory()?;
    if let Some(stamp) = &manifest_stamp {
        unlink_inspected_file(instances, &manifest_name, stamp)?;
        report.metadata_removed += 1;
    }
    remove_dead_tombstone(instances, instance_id)?;
    sync_directory(instances)
}

pub(super) fn maintain(
    bridge_directory: &Path,
    evidence: &MaintenanceEvidence,
    clock: Arc<dyn Clock>,
) -> Result<MaintenanceReport, ArtifactError> {
    let mut report = MaintenanceReport::default();
    let mut scopes: BTreeSet<(String, String, String)> = BTreeSet::new();
    let bridge = open_or_create_bridge(bridge_directory)?;
    let instances = match open_existing_child_directory(&bridge, "instances", true) {
        Ok(instances) => instances,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(report),
        Err(error) => return Err(map_io(error)),
    };
    let names = list_directory(&instances)?;
    let mut dead_instance_candidates: Vec<(String, u64)> = Vec::new();
    for name in names {
        let instance_id = String::from_utf8_lossy(&name).into_owned();
        if !valid_hex32(&instance_id) {
            continue;
        }
        report.instances += 1;
        let instance = match open_existing_child_directory(&instances, &instance_id, true) {
            Ok(instance) => instance,
            Err(error) => {
                note_pending(
                    &mut report,
                    instance_id,
                    &format!("Instance directory could not be verified: {error}"),
                );
                continue;
            }
        };
        let now_unix = clock.now_unix_ms().min(MAX_SAFE_INTEGER);
        let _journal_guard = match lock_instance(&instance) {
            Ok(guard) => guard,
            Err(error) => {
                note_pending(&mut report, instance_id, error.message());
                continue;
            }
        };
        let mut journal = MaintenanceJournal::load(&instance).ok();
        let mut death_first_observed = None;
        if evidence.dead_instances.contains(&instance_id) {
            let anchor = journal.as_mut().map_or_else(
                || {
                    evidence
                        .dead_instance_unix_ms
                        .get(&instance_id)
                        .copied()
                        .unwrap_or(now_unix)
                },
                |journal| {
                    journal.terminal_deadline(
                        instance_key(&instance_id),
                        evidence.dead_instance_unix_ms.get(&instance_id).copied(),
                        now_unix,
                    )
                },
            );
            match ensure_dead_tombstone(&instances, &instance_id, anchor) {
                Ok(first) => death_first_observed = Some(first),
                Err(_) => note_pending(
                    &mut report,
                    format!("{instance_id}:death-tombstone"),
                    "confirmed-death tombstone could not be persisted; instance cleanup pinned",
                ),
            }
        }
        let store_root = match open_existing_child_directory(&instance, "artifacts-v1", true) {
            Ok(root) => Some(root),
            Err(error) if error.kind() == io::ErrorKind::NotFound => None,
            Err(_) => {
                note_pending(
                    &mut report,
                    format!("{instance_id}:artifact-root"),
                    "the private artifact directory could not be verified",
                );
                None
            }
        };
        if let Some(store_root) = store_root {
            let artifacts = list_directory(&store_root)?;
            for name in artifacts {
                let artifact_id = String::from_utf8_lossy(&name).into_owned();
                if !valid_artifact_id(&artifact_id) {
                    continue;
                }
                report.artifacts_seen += 1;
                let Ok(directory) = open_existing_child_directory(&store_root, &artifact_id, true)
                else {
                    report.quarantined.push(artifact_id);
                    continue;
                };
                let manifest = match read_charge_manifest(&directory) {
                    Ok(manifest) => manifest,
                    Err(_) => {
                        report.quarantined.push(artifact_id);
                        continue;
                    }
                };
                let recorded_owner = match read_cleanup_owner(&directory, &artifact_id) {
                    Ok(owner)
                        if owner
                            .as_ref()
                            .is_none_or(|owner| owner.instance_id == instance_id) =>
                    {
                        owner
                    }
                    _ => {
                        note_pending(
                            &mut report,
                            artifact_id,
                            "contested artifact owner manifest",
                        );
                        continue;
                    }
                };
                let terminal = evidence
                    .terminal_artifacts
                    .get(&(instance_id.clone(), artifact_id.clone()));
                if terminal.is_some_and(|proof| {
                    proof.owner.validate().is_err()
                        || proof.owner.instance_id != instance_id
                        || recorded_owner
                            .as_ref()
                            .is_some_and(|owner| owner != &proof.owner)
                }) {
                    note_pending(
                        &mut report,
                        artifact_id,
                        "terminal artifact owner does not match the recorded owner",
                    );
                    continue;
                }
                let Some(owner) =
                    recorded_owner.or_else(|| terminal.map(|proof| proof.owner.clone()))
                else {
                    note_pending(
                        &mut report,
                        artifact_id,
                        "journal-less staging has no artifact-specific terminal evidence",
                    );
                    continue;
                };
                scopes.insert((
                    instance_id.clone(),
                    owner.session_id.clone(),
                    owner.project_id.clone(),
                ));
                let state = manifest
                    .as_ref()
                    .and_then(|manifest| manifest.get("state"))
                    .and_then(Value::as_str);
                if state == Some("retired") {
                    continue;
                }
                let reason = terminal.map(|proof| proof.reason).or_else(|| {
                    (death_first_observed.is_some()
                        || evidence
                            .dead_generations
                            .contains(&(instance_id.clone(), owner.session_id.clone())))
                    .then_some(RetireReason::Lost)
                });
                let Some(reason) = reason else {
                    note_pending(
                        &mut report,
                        artifact_id,
                        "no exact terminal artifact or confirmed-death evidence",
                    );
                    continue;
                };
                let Ok(scope) =
                    VerifiedScope::new(&instance_id, &owner.session_id, &owner.project_id)
                else {
                    note_pending(&mut report, artifact_id, "artifact owner scope is invalid");
                    continue;
                };
                let Ok(store) =
                    ArtifactStore::open_with_clock(bridge_directory, scope, clock.clone())
                else {
                    note_pending(
                        &mut report,
                        artifact_id,
                        "artifact store is unavailable for cleanup",
                    );
                    continue;
                };
                let result = store.inner.try_lock().and_then(|_lock| {
                    if state == Some("ready") {
                        store
                            .inner
                            .retire_owned_locked(&store, &artifact_id, reason, Some(&owner))
                    } else {
                        store
                            .inner
                            .cleanup_staging_locked(&store, &owner, &artifact_id)
                    }
                });
                match result {
                    Ok(true) => {
                        if state == Some("ready") {
                            report.artifacts_retired += 1;
                        } else {
                            report.staging_cleaned += 1;
                        }
                    }
                    Err(error) => note_pending(&mut report, artifact_id, error.message()),
                    Ok(false) => note_pending(
                        &mut report,
                        artifact_id,
                        "artifact cleanup failed and remains pending",
                    ),
                }
            }
        }
        if let Some(journal) = journal.as_mut() {
            // The Windows backend currently owns artifact, tombstone and
            // instance-root lifecycle.  Other instance trees are inspected but
            // never deleted without the POSIX-specific journal proofs; unknown
            // state stays pinned and visible in the report.
            journal.finish_pass(false);
            if journal.recovered {
                note_pending(
                    &mut report,
                    format!("{instance_id}:maintenance-journal"),
                    "oversized or malformed legacy maintenance journal quarantined; deadlines restarted conservatively",
                );
            }
            if journal.compacted > 0 {
                note_pending(
                    &mut report,
                    format!("{instance_id}:maintenance-journal"),
                    "maintenance journal compacted to its bounded contract; dropped deadlines restart conservatively",
                );
            }
            if journal.save(&instance).is_err() {
                note_pending(
                    &mut report,
                    format!("{instance_id}:maintenance-journal"),
                    "maintenance journal could not be persisted",
                );
            }
        } else {
            note_pending(
                &mut report,
                instance_id.clone(),
                "maintenance journal lock/read unavailable; metadata pinned",
            );
        }
        if let Some(first_observed) = death_first_observed {
            dead_instance_candidates.push((instance_id.clone(), first_observed));
        }
    }
    for (instance_id, session_id, project_id) in scopes {
        let Ok(scope) = VerifiedScope::new(&instance_id, &session_id, &project_id) else {
            continue;
        };
        let Ok(store) = ArtifactStore::open_with_clock(bridge_directory, scope, clock.clone())
        else {
            continue;
        };
        match store.inner.try_lock().and_then(|_lock| {
            let mut sweep = SweepReport::default();
            store.inner.sweep_locked(&store, &mut sweep, false)?;
            Ok(sweep)
        }) {
            Ok(sweep) => {
                report.scopes_swept += 1;
                report.retention_retired += sweep.retired;
                report.tombstones_removed += sweep.removed;
                for artifact in sweep.pending_cleanup {
                    if !report.pending_reasons.contains_key(&artifact) {
                        note_pending(
                            &mut report,
                            artifact,
                            "artifact retention cleanup remains pending",
                        );
                    }
                }
            }
            Err(_) => {
                note_pending(
                    &mut report,
                    format!("{instance_id}/{session_id}/{project_id}"),
                    "retention sweep failed for scope",
                );
            }
        }
    }
    let now_unix = clock.now_unix_ms().min(MAX_SAFE_INTEGER);
    for (instance_id, first_observed) in dead_instance_candidates {
        if first_observed
            .checked_add(TOMBSTONE_MS)
            .is_none_or(|cleanup| now_unix < cleanup)
        {
            continue;
        }
        match cleanup_dead_instance(&instances, &instance_id, now_unix, &mut report) {
            Ok(()) => {}
            Err(error) => note_pending(&mut report, instance_id, error.message()),
        }
    }
    let mut cleanup_ids: BTreeSet<String> = BTreeSet::new();
    for name in list_directory(&instances)? {
        let name = String::from_utf8_lossy(&name).into_owned();
        if let Some(instance_id) = name.strip_suffix(DEAD_TOMBSTONE_SUFFIX) {
            if valid_hex32(instance_id) {
                cleanup_ids.insert(instance_id.to_owned());
            }
        } else if let Some(instance_id) = name.strip_suffix(".json")
            && valid_hex32(instance_id)
        {
            cleanup_ids.insert(instance_id.to_owned());
        }
    }
    for instance_id in cleanup_ids {
        let has_tree = stat_at_optional(&instances, instance_id.as_bytes())
            .map(|stamp| stamp.is_some())
            .unwrap_or(true);
        let registry_name = format!("{instance_id}.json");
        let has_registry = stat_at_optional(&instances, registry_name.as_bytes())
            .map(|stamp| stamp.is_some())
            .unwrap_or(true);
        let has_tombstone =
            stat_at_optional(&instances, dead_tombstone_name(&instance_id).as_bytes())
                .map(|stamp| stamp.is_some())
                .unwrap_or(true);
        if !has_tree && !has_registry && !has_tombstone {
            continue;
        }
        let dead = evidence.dead_instances.contains(&instance_id);
        if has_registry && !dead {
            note_pending(
                &mut report,
                instance_id,
                "dead instance registry has no confirmed-death evidence; pinned",
            );
            continue;
        }
        if has_registry || (has_tree && dead) {
            if let Err(error) =
                cleanup_dead_instance(&instances, &instance_id, now_unix, &mut report)
            {
                note_pending(&mut report, instance_id, error.message());
            }
        } else if !has_tree && has_tombstone {
            match read_dead_tombstone(&instances, &instance_id) {
                Ok(Some(first_observed))
                    if first_observed
                        .checked_add(TOMBSTONE_MS)
                        .is_some_and(|cleanup| now_unix >= cleanup) =>
                {
                    let _ = remove_dead_tombstone(&instances, &instance_id);
                }
                Ok(_) => {}
                Err(_) => note_pending(
                    &mut report,
                    format!("{instance_id}:death-tombstone"),
                    "malformed confirmed-death tombstone; pinned",
                ),
            }
        } else if has_tree && has_tombstone {
            if let Err(error) =
                cleanup_dead_instance(&instances, &instance_id, now_unix, &mut report)
            {
                note_pending(&mut report, instance_id, error.message());
            }
        } else if has_tree && !dead {
            note_pending(
                &mut report,
                instance_id,
                "live/unknown instance tree has no confirmed-death evidence; pinned",
            );
        }
    }
    Ok(report)
}

pub(super) struct StagingInner<'a> {
    pub(super) artifact_id: String,
    pub(super) owner: Owner,
    pub(super) file: StdFile,
    pub(super) _marker: std::marker::PhantomData<&'a ArtifactStore>,
}

#[path = "artifacts_windows_bridge_fs.rs"]
pub(crate) mod bridge_fs;
