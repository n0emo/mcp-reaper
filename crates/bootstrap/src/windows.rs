//! Native Windows helpers and cross-platform path/argument validation for
//! `reaper_mcp_reaper`.
//!
//! Pure validation and normalization run on every target so unit tests cover
//! Windows path safety, spool containment, PID parsing and command validation
//! everywhere. Win32 and NT system calls are compiled only on Windows targets.

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct NormalizedWindowsPath {
    pub root_prefix: String,
    pub components: Vec<String>,
    pub full: String,
}

pub fn parse_pid_arg(raw: &str) -> Result<Option<u32>, &'static str> {
    if raw.is_empty() || raw == "self" {
        return Ok(None);
    }
    if raw.len() > 10 || !raw.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err("invalid process id");
    }
    let parsed = raw.parse::<u64>().map_err(|_| "invalid process id")?;
    if parsed == 0 || parsed > u64::from(u32::MAX) {
        return Err("process id out of range");
    }
    Ok(Some(parsed as u32))
}

pub fn is_safe_windows_component(name: &str) -> bool {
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
        .trim_end_matches(['.', ' ']);
    let upper = stem.to_ascii_uppercase();
    if matches!(
        upper.as_str(),
        "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
    ) {
        return false;
    }
    if let Some(suffix) = upper
        .strip_prefix("COM")
        .or_else(|| upper.strip_prefix("LPT"))
    {
        let mut chars = suffix.chars();
        if let (Some(ch), None) = (chars.next(), chars.next())
            && matches!(ch, '1'..='9' | '\u{00B9}' | '\u{00B2}' | '\u{00B3}')
        {
            return false;
        }
    }
    true
}

pub fn normalize_windows_path(raw: &str) -> Result<NormalizedWindowsPath, String> {
    if raw.is_empty() || raw.contains('\0') {
        return Err("Use an absolute DOS or UNC file path.".to_owned());
    }
    if raw.starts_with(r"\\?\")
        || raw.starts_with(r"\\.\")
        || raw.starts_with("//?/")
        || raw.starts_with("//./")
    {
        return Err("Win32 device-namespace paths are not permitted.".to_owned());
    }
    let replaced = raw.replace('/', "\\");
    let bytes = replaced.as_bytes();
    let (root_prefix, rest) = if bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && bytes[2] == b'\\'
    {
        let drive = (bytes[0] as char).to_ascii_uppercase();
        (format!("{drive}:\\"), &replaced[3..])
    } else if let Some(after_slashes) = replaced.strip_prefix(r"\\") {
        let mut parts = after_slashes.splitn(3, '\\');
        let server = parts.next().unwrap_or("");
        let share = parts.next().unwrap_or("");
        let tail = parts.next().unwrap_or("");
        if server.is_empty()
            || share.is_empty()
            || server == "."
            || server == ".."
            || server.contains(':')
            || server.bytes().any(|byte| byte < 0x20)
            || !is_safe_windows_component(share)
        {
            return Err("Use an absolute DOS or UNC file path.".to_owned());
        }
        (format!(r"\\{server}\{share}\"), tail)
    } else {
        return Err("Use an absolute DOS or UNC file path.".to_owned());
    };

    let mut components = Vec::new();
    for part in rest.split('\\') {
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            if components.pop().is_none() {
                return Err("A Windows path escapes its volume root.".to_owned());
            }
            continue;
        }
        if !is_safe_windows_component(part) {
            return Err("A Windows path component is unsafe.".to_owned());
        }
        components.push(part.to_owned());
    }

    let full = if components.is_empty() {
        root_prefix.clone()
    } else {
        format!("{root_prefix}{}", components.join("\\"))
    };
    Ok(NormalizedWindowsPath {
        root_prefix,
        components,
        full,
    })
}

pub fn ensure_under_spool(
    path: &NormalizedWindowsPath,
    spool: &NormalizedWindowsPath,
) -> Result<usize, String> {
    if spool.components.is_empty() {
        return Err("The private directory spool cannot be a volume root.".to_owned());
    }
    if !path.root_prefix.eq_ignore_ascii_case(&spool.root_prefix)
        || path.components.len() < spool.components.len()
        || !path.components[..spool.components.len()]
            .iter()
            .zip(&spool.components)
            .all(|(left, right)| left.eq_ignore_ascii_case(right))
    {
        return Err("The private directory escapes the spool.".to_owned());
    }
    Ok(spool.components.len())
}

pub fn same_parent(
    temp: &NormalizedWindowsPath,
    dest: &NormalizedWindowsPath,
) -> Result<(NormalizedWindowsPath, String, String), String> {
    if temp.components.is_empty() || dest.components.is_empty() {
        return Err("Publish paths must name files inside a directory.".to_owned());
    }
    if !temp.root_prefix.eq_ignore_ascii_case(&dest.root_prefix)
        || temp.components.len() != dest.components.len()
        || !temp.components[..temp.components.len() - 1]
            .iter()
            .zip(&dest.components[..dest.components.len() - 1])
            .all(|(left, right)| left.eq_ignore_ascii_case(right))
    {
        return Err("Temporary and destination paths must share the same parent directory.".into());
    }
    let temp_name = temp.components.last().cloned().unwrap_or_default();
    let dest_name = dest.components.last().cloned().unwrap_or_default();
    if temp_name.eq_ignore_ascii_case(&dest_name) {
        return Err("Temporary and destination filenames must differ.".to_owned());
    }
    let parent_components = temp.components[..temp.components.len() - 1].to_vec();
    let parent_full = if parent_components.is_empty() {
        temp.root_prefix.clone()
    } else {
        format!("{}{}", temp.root_prefix, parent_components.join("\\"))
    };
    Ok((
        NormalizedWindowsPath {
            root_prefix: temp.root_prefix.clone(),
            components: parent_components,
            full: parent_full,
        },
        temp_name,
        dest_name,
    ))
}

pub fn validate_launch_hidden_args(
    application: &str,
    command_line: &str,
    system_root: Option<&str>,
) -> Result<(), String> {
    let sys_root = system_root
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .unwrap_or(r"C:\Windows")
        .trim_end_matches(['\\', '/']);
    let expected = format!(r"{sys_root}\System32\WindowsPowerShell\v1.0\powershell.exe");
    if !application.eq_ignore_ascii_case(&expected) {
        return Err("Unexpected hidden helper application path.".to_owned());
    }
    let prefix = format!("{expected} -NoProfile -NonInteractive -WindowStyle Hidden");
    if command_line.len() < prefix.len() {
        return Err("Unexpected hidden helper command line.".to_owned());
    }
    let (head, tail) = command_line.split_at(prefix.len());
    if !head.eq_ignore_ascii_case(&prefix)
        || (!tail.is_empty() && !tail.starts_with(char::is_whitespace))
    {
        return Err("Unexpected hidden helper command options.".to_owned());
    }
    Ok(())
}

pub fn validate_scoped_inventory_args(
    root: &str,
    relative: &str,
    limit: i32,
) -> Result<(NormalizedWindowsPath, Vec<String>, usize), String> {
    if !(1..=65536).contains(&limit) {
        return Err("Invalid inventory limit.".to_owned());
    }
    let spool = normalize_windows_path(root)?;
    if relative.is_empty()
        || relative.contains('\0')
        || relative.starts_with('/')
        || relative.ends_with('/')
        || relative.contains("//")
        || relative.contains('\\')
    {
        return Err("The inventory relative path is invalid.".to_owned());
    }
    let mut segments = Vec::new();
    for segment in relative.split('/') {
        if segment.is_empty()
            || segment == "."
            || segment == ".."
            || !is_safe_windows_component(segment)
        {
            return Err("A Windows inventory path component is unsafe.".to_owned());
        }
        segments.push(segment.to_owned());
    }
    let mut combined = spool.components.clone();
    combined.extend(segments.iter().cloned());
    let target = NormalizedWindowsPath {
        root_prefix: spool.root_prefix.clone(),
        full: format!("{}{}", spool.root_prefix, combined.join("\\")),
        components: combined,
    };
    ensure_under_spool(&target, &spool)?;
    Ok((spool, segments, limit as usize))
}

#[cfg(windows)]
mod native {
    use super::{
        NormalizedWindowsPath, ensure_under_spool, is_safe_windows_component,
        normalize_windows_path, parse_pid_arg, same_parent, validate_launch_hidden_args,
        validate_scoped_inventory_args,
    };
    use std::ffi::c_void;
    use std::fmt::Write as _;
    use std::fs::File as StdFile;
    use std::io::{self, Write};
    use std::os::windows::ffi::OsStrExt;
    use std::os::windows::io::{AsRawHandle, FromRawHandle, RawHandle};
    use std::path::Path;

    type Handle = RawHandle;
    type Dword = u32;
    type Bool = i32;
    type NtStatus = i32;

    const INVALID_HANDLE_VALUE: Handle = -1isize as Handle;

    const MAX_PRIVATE_PUBLISH_BYTES: usize = 2 * 1024 * 1024;

    const PROCESS_QUERY_LIMITED_INFORMATION: Dword = 0x1000;
    const SYNCHRONIZE: Dword = 0x0010_0000;
    const WAIT_OBJECT_0: Dword = 0;
    const WAIT_TIMEOUT: Dword = 258;
    const ERROR_INVALID_PARAMETER: i32 = 87;
    const ERROR_MORE_DATA: i32 = 234;
    const ERROR_CANT_ACCESS_FILE: i32 = 1920;
    const ERROR_REPARSE_POINT_ENCOUNTERED: i32 = 4395;

    const GENERIC_READ: Dword = 0x8000_0000;
    const GENERIC_WRITE: Dword = 0x4000_0000;
    const DELETE: Dword = 0x0001_0000;
    const READ_CONTROL: Dword = 0x0002_0000;
    const WRITE_DAC: Dword = 0x0004_0000;
    const FILE_LIST_DIRECTORY: Dword = 0x0000_0001;
    const FILE_TRAVERSE: Dword = 0x0000_0020;
    const FILE_DELETE_CHILD: Dword = 0x0000_0040;
    const FILE_READ_ATTRIBUTES: Dword = 0x0000_0080;
    const FILE_ALL_ACCESS: Dword = 0x001f_01ff;

    const DIRECTORY_WALK: Dword = FILE_TRAVERSE | FILE_READ_ATTRIBUTES | SYNCHRONIZE;
    const DIRECTORY_READ: Dword =
        FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE;
    const DIRECTORY_WRITE: Dword = DIRECTORY_READ | GENERIC_WRITE | FILE_DELETE_CHILD;

    const FILE_SHARE_READ: Dword = 0x0000_0001;
    const FILE_SHARE_WRITE: Dword = 0x0000_0002;
    const FILE_SHARE_DELETE: Dword = 0x0000_0004;
    const SHARE_ALL: Dword = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE;

    const OPEN_EXISTING: Dword = 3;
    const FILE_OPEN: Dword = 1;
    const FILE_CREATE: Dword = 2;
    const FILE_DIRECTORY_FILE: Dword = 0x0000_0001;
    const FILE_SYNCHRONOUS_IO_NONALERT: Dword = 0x0000_0020;
    const FILE_NON_DIRECTORY_FILE: Dword = 0x0000_0040;
    const FILE_OPEN_REPARSE_POINT: Dword = 0x0020_0000;
    const OBJ_CASE_INSENSITIVE: Dword = 0x0000_0040;
    const OBJ_DONT_REPARSE: Dword = 0x0000_1000;

    const FILE_ATTRIBUTE_DIRECTORY: Dword = 0x0000_0010;
    const FILE_ATTRIBUTE_DEVICE: Dword = 0x0000_0040;
    const FILE_ATTRIBUTE_NORMAL: Dword = 0x0000_0080;
    const FILE_ATTRIBUTE_REPARSE_POINT: Dword = 0x0000_0400;
    const FILE_FLAG_BACKUP_SEMANTICS: Dword = 0x0200_0000;
    const FILE_FLAG_OPEN_REPARSE_POINT: Dword = 0x0020_0000;

    const FILE_BASIC_INFO_CLASS: u32 = 0;
    const FILE_NAME_INFO_CLASS: u32 = 2;
    const FILE_DISPOSITION_INFO_CLASS: u32 = 4;
    const FILE_STREAM_INFO_CLASS: u32 = 7;
    const FILE_ATTRIBUTE_TAG_INFO_CLASS: u32 = 9;
    const FILE_RENAME_INFORMATION_CLASS: Dword = 10;

    const SE_FILE_OBJECT: Dword = 1;
    const OWNER_SECURITY_INFORMATION: Dword = 0x0000_0001;
    const DACL_SECURITY_INFORMATION: Dword = 0x0000_0004;
    const PROTECTED_DACL_SECURITY_INFORMATION: Dword = 0x8000_0000;
    const TOKEN_QUERY: Dword = 0x0008;
    const TOKEN_USER_INFORMATION_CLASS: Dword = 1;
    const ACL_REVISION: Dword = 2;
    const ACL_SIZE_INFORMATION_CLASS: Dword = 2;
    const ACCESS_ALLOWED_ACE_TYPE: u8 = 0;
    const ACCESS_DENIED_ACE_TYPE: u8 = 1;
    const OBJECT_INHERIT_ACE: Dword = 0x01;
    const CONTAINER_INHERIT_ACE: Dword = 0x02;
    const WIN_LOCAL_SYSTEM_SID: Dword = 22;
    const SE_DACL_PROTECTED: u16 = 0x1000;

    const CREATE_NO_WINDOW: Dword = 0x0800_0000;

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct FileTime {
        low: Dword,
        high: Dword,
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
    struct FileStreamInfo {
        next_entry_offset: Dword,
        stream_name_length: Dword,
        stream_size: i64,
        stream_allocation_size: i64,
        stream_name: [u16; 1],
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
    struct SecurityDescriptor {
        revision: u8,
        reserved: u8,
        control: u16,
        owner: *mut c_void,
        group: *mut c_void,
        sacl: *mut c_void,
        dacl: *mut c_void,
    }

    #[repr(C)]
    struct FileRenameInfo {
        replace_if_exists: Dword,
        root_directory: Handle,
        file_name_length: Dword,
        file_name: [u16; 1],
    }

    #[repr(C)]
    struct Sid1 {
        revision: u8,
        sub_authority_count: u8,
        identifier_authority: [u8; 6],
        sub_authority: [u32; 1],
    }

    #[repr(C)]
    struct Sid2 {
        revision: u8,
        sub_authority_count: u8,
        identifier_authority: [u8; 6],
        sub_authority: [u32; 2],
    }

    #[repr(C)]
    struct StartupInfoW {
        cb: Dword,
        reserved: *mut u16,
        desktop: *mut u16,
        title: *mut u16,
        x: Dword,
        y: Dword,
        x_size: Dword,
        y_size: Dword,
        x_count_chars: Dword,
        y_count_chars: Dword,
        fill_attribute: Dword,
        flags: Dword,
        show_window: u16,
        cb_reserved2: u16,
        lp_reserved2: *mut u8,
        h_std_input: Handle,
        h_std_output: Handle,
        h_std_error: Handle,
    }

    #[repr(C)]
    struct ProcessInformation {
        h_process: Handle,
        h_thread: Handle,
        process_id: Dword,
        thread_id: Dword,
    }

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn OpenProcess(access: Dword, inherit: Bool, process_id: Dword) -> Handle;
        fn GetCurrentProcess() -> Handle;
        fn GetCurrentProcessId() -> Dword;
        fn GetProcessTimes(
            handle: Handle,
            creation: *mut FileTime,
            exit: *mut FileTime,
            kernel: *mut FileTime,
            user: *mut FileTime,
        ) -> Bool;
        fn WaitForSingleObject(handle: Handle, milliseconds: Dword) -> Dword;
        fn CloseHandle(handle: Handle) -> Bool;
        fn CreateFileW(
            name: *const u16,
            access: Dword,
            share: Dword,
            security: *mut c_void,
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
        fn SetFileInformationByHandle(
            file: Handle,
            class: u32,
            info: *mut c_void,
            size: Dword,
        ) -> Bool;
        fn LocalFree(memory: *mut c_void) -> *mut c_void;
        fn CreateProcessW(
            application: *const u16,
            command_line: *mut u16,
            process_attributes: *mut c_void,
            thread_attributes: *mut c_void,
            inherit_handles: Bool,
            creation_flags: Dword,
            environment: *mut c_void,
            current_directory: *const u16,
            startup_info: *mut StartupInfoW,
            process_information: *mut ProcessInformation,
        ) -> Bool;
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
        fn GetLengthSid(sid: *mut c_void) -> Dword;
        fn EqualSid(left: *mut c_void, right: *mut c_void) -> Bool;
        fn CreateWellKnownSid(
            kind: Dword,
            domain: *mut c_void,
            sid: *mut c_void,
            size: *mut Dword,
        ) -> Bool;
        fn InitializeAcl(acl: *mut c_void, size: Dword, revision: Dword) -> Bool;
        fn AddAccessAllowedAceEx(
            acl: *mut c_void,
            revision: Dword,
            flags: Dword,
            mask: Dword,
            sid: *mut c_void,
        ) -> Bool;
        fn InitializeSecurityDescriptor(
            descriptor: *mut SecurityDescriptor,
            revision: Dword,
        ) -> Bool;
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
        fn SetSecurityInfo(
            handle: Handle,
            object_type: Dword,
            info: Dword,
            owner: *mut c_void,
            group: *mut c_void,
            dacl: *mut c_void,
            sacl: *mut c_void,
        ) -> Dword;
        fn GetAclInformation(
            acl: *mut c_void,
            info: *mut c_void,
            size: Dword,
            class: Dword,
        ) -> Bool;
        fn GetAce(acl: *mut c_void, index: Dword, ace: *mut *mut c_void) -> Bool;
    }

    struct OwnedHandle(Handle);

    impl OwnedHandle {
        fn wrap(handle: Handle) -> Option<Self> {
            if handle.is_null() || handle == INVALID_HANDLE_VALUE {
                None
            } else {
                Some(Self(handle))
            }
        }
    }

    impl Drop for OwnedHandle {
        fn drop(&mut self) {
            // SAFETY: owned valid Win32 handle.
            unsafe {
                CloseHandle(self.0);
            }
        }
    }

    fn creation_filetime(handle: Handle) -> Option<u64> {
        let mut creation = FileTime::default();
        let mut exit = FileTime::default();
        let mut kernel = FileTime::default();
        let mut user = FileTime::default();
        // SAFETY: valid process handle and writable FILETIME pointers.
        let ok =
            unsafe { GetProcessTimes(handle, &mut creation, &mut exit, &mut kernel, &mut user) };
        if ok == 0 {
            return None;
        }
        let value = (u64::from(creation.high) << 32) | u64::from(creation.low);
        (value > 0).then_some(value)
    }

    pub fn process_identity(pid_arg: &str) -> (bool, String) {
        let parsed = match parse_pid_arg(pid_arg) {
            Ok(parsed) => parsed,
            Err(message) => return (false, format!("error\t{message}")),
        };
        match parsed {
            None => {
                // SAFETY: pseudo-handle / current process ID never fail.
                let pid = unsafe { GetCurrentProcessId() };
                let Some(creation) = creation_filetime(unsafe { GetCurrentProcess() }) else {
                    return (false, "error\tGetProcessTimes failed".to_owned());
                };
                (
                    true,
                    format!("alive\t{pid}\t{creation}\twindows-creation-handle"),
                )
            }
            Some(pid) => {
                // SAFETY: OpenProcess returns null or a valid process handle.
                let raw =
                    unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, 0, pid) };
                let Some(handle) = OwnedHandle::wrap(raw) else {
                    let code = io::Error::last_os_error().raw_os_error();
                    return if code == Some(ERROR_INVALID_PARAMETER) {
                        (false, "absent".to_owned())
                    } else {
                        (false, "error\tOpenProcess denied or failed".to_owned())
                    };
                };
                let Some(creation) = creation_filetime(handle.0) else {
                    return (false, "error\tGetProcessTimes failed".to_owned());
                };
                // SAFETY: handle has SYNCHRONIZE access.
                match unsafe { WaitForSingleObject(handle.0, 0) } {
                    WAIT_OBJECT_0 => (false, "absent".to_owned()),
                    WAIT_TIMEOUT => (
                        true,
                        format!("alive\t{pid}\t{creation}\twindows-creation-handle"),
                    ),
                    _ => (false, "error\tWaitForSingleObject failed".to_owned()),
                }
            }
        }
    }

    fn wide_nul(text: &str) -> Vec<u16> {
        Path::new(text)
            .as_os_str()
            .encode_wide()
            .chain(Some(0))
            .collect()
    }

    fn raw_file(handle: Handle) -> io::Result<StdFile> {
        if handle == INVALID_HANDLE_VALUE || handle.is_null() {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: valid non-null Win32 file/directory handle.
        Ok(unsafe { StdFile::from_raw_handle(handle) })
    }

    fn nt_error(status: NtStatus) -> io::Error {
        // SAFETY: pure status conversion in ntdll.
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
        // SAFETY: handle is valid and `info` is properly initialized.
        if unsafe { GetFileInformationByHandle(handle, &mut info) } == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(info)
    }

    fn file_stamp(handle: Handle) -> io::Result<(ByHandleFileInformation, String)> {
        let info = handle_info(handle)?;
        let mut basic = [0u8; 40];
        // SAFETY: `basic` is a 40-byte buffer matching `FILE_BASIC_INFO`.
        let ok = unsafe {
            GetFileInformationByHandleEx(
                handle,
                FILE_BASIC_INFO_CLASS,
                basic.as_mut_ptr().cast(),
                basic.len() as Dword,
            )
        };
        let (change_low, change_high) = if ok != 0 {
            (
                u32::from_le_bytes([basic[24], basic[25], basic[26], basic[27]]),
                u32::from_le_bytes([basic[28], basic[29], basic[30], basic[31]]),
            )
        } else {
            (0, 0)
        };
        let stamp = format!(
            "{}:{}:{}:{}:{}:{}:{}:{}:{}:{}:{}:{}",
            info.volume_serial_number,
            info.file_index_high,
            info.file_index_low,
            info.number_of_links,
            info.file_size_high,
            info.file_size_low,
            info.creation_time_high,
            info.creation_time_low,
            info.last_write_time_high,
            info.last_write_time_low,
            change_high,
            change_low,
        );
        Ok((info, stamp))
    }

    fn hex_bytes(bytes: &[u8]) -> String {
        let mut out = String::with_capacity(bytes.len() * 2);
        for &byte in bytes {
            let _ = write!(&mut out, "{byte:02x}");
        }
        out
    }

    fn reject_attribute_tag(handle: Handle) -> io::Result<Dword> {
        let mut info = FileAttributeTagInfo {
            file_attributes: 0,
            reparse_tag: 0,
        };
        // SAFETY: handle is valid and buffer size matches `FileAttributeTagInfo`.
        let ok = unsafe {
            GetFileInformationByHandleEx(
                handle,
                FILE_ATTRIBUTE_TAG_INFO_CLASS,
                (&mut info as *mut FileAttributeTagInfo).cast(),
                std::mem::size_of::<FileAttributeTagInfo>() as Dword,
            )
        };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        if info.file_attributes & FILE_ATTRIBUTE_REPARSE_POINT != 0 || info.reparse_tag != 0 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "The path is a reparse point or symlink.",
            ));
        }
        if info.file_attributes & FILE_ATTRIBUTE_DEVICE != 0 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "Device entries are not accepted.",
            ));
        }
        Ok(info.file_attributes)
    }

    fn check_directory_handle(file: StdFile) -> io::Result<StdFile> {
        let attributes = reject_attribute_tag(file.as_raw_handle())?;
        if attributes & FILE_ATTRIBUTE_DIRECTORY == 0 {
            return Err(io::Error::new(
                io::ErrorKind::NotADirectory,
                "The path is not a directory.",
            ));
        }
        Ok(file)
    }

    fn check_volume_root(directory: &StdFile) -> io::Result<()> {
        let mut name_info = [0u32; 2];
        // SAFETY: FILE_NAME_INFO returns at least 4+2 bytes for `\` root.
        let ok = unsafe {
            GetFileInformationByHandleEx(
                directory.as_raw_handle(),
                FILE_NAME_INFO_CLASS,
                name_info.as_mut_ptr().cast(),
                std::mem::size_of_val(&name_info) as Dword,
            )
        };
        if ok == 0 || name_info[0] != 2 || name_info[1] as u16 != b'\\' as u16 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "Directory operations must start at a real volume or share root.",
            ));
        }
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn nt_open_at_with(
        parent: &StdFile,
        name: &str,
        access: Dword,
        disposition: Dword,
        options: Dword,
        file_attributes: Dword,
        share: Dword,
        security: Option<&mut SecurityDescriptor>,
    ) -> io::Result<StdFile> {
        if !is_safe_windows_component(name) {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "A Windows path component is unsafe.",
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
            root_directory: parent.as_raw_handle(),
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
        // SAFETY: `unicode` and `attributes` remain valid for the duration of NtCreateFile.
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

    fn current_user_sid() -> io::Result<Vec<u8>> {
        let mut token: Handle = std::ptr::null_mut();
        // SAFETY: opens the current process access token for querying user SID.
        if unsafe { OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) } == 0 {
            return Err(io::Error::last_os_error());
        }
        let result = (|| {
            let mut length = 0u32;
            // SAFETY: queries required buffer size.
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
                return Err(io::Error::last_os_error());
            }
            let mut storage = vec![0u64; (length as usize).div_ceil(8)];
            let buffer = storage.as_mut_ptr().cast::<u8>();
            // SAFETY: storage is 8-byte aligned and sized to `length`.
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
                return Err(io::Error::last_os_error());
            }
            // SAFETY: TokenUser resides at the start of the buffer.
            let user = unsafe { &*buffer.cast::<TokenUser>() };
            let sid_length = unsafe { GetLengthSid(user.user.sid) } as usize;
            if sid_length == 0 {
                return Err(io::Error::last_os_error());
            }
            // SAFETY: SID length bytes are valid inside `storage`.
            Ok(
                unsafe { std::slice::from_raw_parts(user.user.sid.cast::<u8>(), sid_length) }
                    .to_vec(),
            )
        })();
        // SAFETY: `token` was opened by OpenProcessToken.
        unsafe {
            CloseHandle(token);
        }
        result
    }

    fn system_sid() -> io::Result<Vec<u8>> {
        let mut storage = [0u64; 9];
        let buffer = storage.as_mut_ptr().cast::<u8>();
        let mut length = (storage.len() * 8) as Dword;
        // SAFETY: `storage` is 8-byte aligned and large enough for any well-known SID.
        if unsafe {
            CreateWellKnownSid(
                WIN_LOCAL_SYSTEM_SID,
                std::ptr::null_mut(),
                buffer.cast(),
                &mut length,
            )
        } == 0
        {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: `length` bytes were written into `storage`.
        Ok(unsafe { std::slice::from_raw_parts(buffer, length as usize) }.to_vec())
    }

    fn build_private_acl(directory: bool, user: &[u8], system: &[u8]) -> io::Result<Vec<u64>> {
        let size = 8 + (8 + user.len()) + (8 + system.len()) + 32;
        let words = size.div_ceil(8);
        let mut storage = vec![0u64; words];
        let acl = storage.as_mut_ptr().cast::<c_void>();
        // SAFETY: aligned buffer of `size` bytes initialized as an ACL.
        if unsafe { InitializeAcl(acl, size as Dword, ACL_REVISION) } == 0 {
            return Err(io::Error::last_os_error());
        }
        let flags = if directory {
            OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE
        } else {
            0
        };
        for sid in [user, system] {
            // SAFETY: `sid` points to a valid Windows SID.
            if unsafe {
                AddAccessAllowedAceEx(
                    acl,
                    ACL_REVISION,
                    flags,
                    FILE_ALL_ACCESS,
                    sid.as_ptr().cast_mut().cast(),
                )
            } == 0
            {
                return Err(io::Error::last_os_error());
            }
        }
        Ok(storage)
    }

    fn with_private_security<T>(
        directory: bool,
        create: impl FnOnce(&mut SecurityDescriptor) -> io::Result<T>,
    ) -> io::Result<T> {
        let user = current_user_sid()?;
        let system = system_sid()?;
        let mut acl_storage = build_private_acl(directory, &user, &system)?;
        let acl = acl_storage.as_mut_ptr().cast::<c_void>();
        // SAFETY: valid SecurityDescriptor initialized and populated with owned slices.
        let mut descriptor: SecurityDescriptor = unsafe { std::mem::zeroed() };
        if unsafe {
            InitializeSecurityDescriptor(&mut descriptor, 1) == 0
                || SetSecurityDescriptorOwner(&mut descriptor, user.as_ptr().cast_mut().cast(), 0)
                    == 0
                || SetSecurityDescriptorDacl(&mut descriptor, 1, acl, 0) == 0
                || SetSecurityDescriptorControl(
                    &mut descriptor,
                    SE_DACL_PROTECTED,
                    SE_DACL_PROTECTED,
                ) == 0
        } {
            return Err(io::Error::last_os_error());
        }
        create(&mut descriptor)
    }

    fn verify_owner(handle: Handle) -> io::Result<()> {
        let user = current_user_sid()?;
        let mut owner: *mut c_void = std::ptr::null_mut();
        let mut group: *mut c_void = std::ptr::null_mut();
        let mut dacl: *mut c_void = std::ptr::null_mut();
        let mut sacl: *mut c_void = std::ptr::null_mut();
        let mut descriptor: *mut c_void = std::ptr::null_mut();
        // SAFETY: GetSecurityInfo allocates `descriptor` freed via LocalFree below.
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
                "The path does not have the expected Windows owner.",
            ))
        } else {
            Ok(())
        };
        if !descriptor.is_null() {
            // SAFETY: descriptor allocated by GetSecurityInfo.
            unsafe {
                LocalFree(descriptor);
            }
        }
        result
    }

    fn verify_private_acl(handle: Handle) -> io::Result<()> {
        let user = current_user_sid()?;
        let system = system_sid()?;
        let mut owner: *mut c_void = std::ptr::null_mut();
        let mut group: *mut c_void = std::ptr::null_mut();
        let mut dacl: *mut c_void = std::ptr::null_mut();
        let mut sacl: *mut c_void = std::ptr::null_mut();
        let mut descriptor: *mut c_void = std::ptr::null_mut();
        // SAFETY: GetSecurityInfo allocates `descriptor` freed via LocalFree below.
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
                    "The path does not have the expected Windows owner and DACL.",
                ));
            }
            if unsafe { EqualSid(owner, user.as_ptr().cast_mut().cast()) } == 0 {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "The path does not have the expected Windows owner.",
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
                return Err(io::Error::last_os_error());
            }
            for index in 0..info.ace_count {
                let mut ace: *mut c_void = std::ptr::null_mut();
                if unsafe { GetAce(dacl, index, &mut ace) } == 0 {
                    return Err(io::Error::last_os_error());
                }
                if ace.is_null() {
                    return Err(io::Error::new(io::ErrorKind::PermissionDenied, "null ACE"));
                }
                let ace_type = unsafe { *ace.cast::<u8>() };
                if ace_type == ACCESS_DENIED_ACE_TYPE {
                    continue;
                }
                if ace_type != ACCESS_ALLOWED_ACE_TYPE {
                    return Err(io::Error::new(
                        io::ErrorKind::PermissionDenied,
                        "The path has an unsupported access rule.",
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
                let sid = unsafe { ace.cast::<u8>().add(8) }.cast::<c_void>();
                if unsafe { EqualSid(sid, user.as_ptr().cast_mut().cast()) } == 0
                    && unsafe { EqualSid(sid, system.as_ptr().cast_mut().cast()) } == 0
                {
                    return Err(io::Error::new(
                        io::ErrorKind::PermissionDenied,
                        "The path grants access to an unexpected Windows principal.",
                    ));
                }
            }
            Ok(())
        })();
        if !descriptor.is_null() {
            // SAFETY: descriptor allocated by GetSecurityInfo.
            unsafe {
                LocalFree(descriptor);
            }
        }
        result
    }

    fn is_adoptable_root_acl(handle: Handle) -> io::Result<bool> {
        let user = current_user_sid()?;
        let system = system_sid()?;
        let admin = Sid2 {
            revision: 1,
            sub_authority_count: 2,
            identifier_authority: [0, 0, 0, 0, 0, 5],
            sub_authority: [32, 544],
        };
        let owner_rights = Sid1 {
            revision: 1,
            sub_authority_count: 1,
            identifier_authority: [0, 0, 0, 0, 0, 3],
            sub_authority: [4],
        };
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
                return Ok(false);
            }
            if unsafe { EqualSid(owner, user.as_ptr().cast_mut().cast()) } == 0 {
                return Ok(false);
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
                return Err(io::Error::last_os_error());
            }
            for index in 0..info.ace_count {
                let mut ace: *mut c_void = std::ptr::null_mut();
                if unsafe { GetAce(dacl, index, &mut ace) } == 0 {
                    return Err(io::Error::last_os_error());
                }
                if ace.is_null() {
                    return Ok(false);
                }
                let ace_type = unsafe { *ace.cast::<u8>() };
                if ace_type != ACCESS_ALLOWED_ACE_TYPE {
                    return Ok(false);
                }
                let ace_size = unsafe { *ace.cast::<u16>().add(1) } as usize;
                if ace_size < 16 {
                    return Ok(false);
                }
                let sub_authorities = unsafe { *ace.cast::<u8>().add(9) } as usize;
                if 16 + sub_authorities * 4 != ace_size {
                    return Ok(false);
                }
                let sid = unsafe { ace.cast::<u8>().add(8) }.cast::<c_void>();
                let allowed = unsafe { EqualSid(sid, user.as_ptr().cast_mut().cast()) } != 0
                    || unsafe { EqualSid(sid, system.as_ptr().cast_mut().cast()) } != 0
                    || unsafe { EqualSid(sid, (&raw const admin).cast_mut().cast()) } != 0
                    || unsafe { EqualSid(sid, (&raw const owner_rights).cast_mut().cast()) } != 0;
                if !allowed {
                    return Ok(false);
                }
            }
            Ok(true)
        })();
        if !descriptor.is_null() {
            unsafe {
                LocalFree(descriptor);
            }
        }
        result
    }

    fn tighten_root_acl(parent: &StdFile, name: &str) -> io::Result<()> {
        let user = current_user_sid()?;
        let system = system_sid()?;
        let mut acl_storage = build_private_acl(true, &user, &system)?;
        let handle = nt_open_at_with(
            parent,
            name,
            READ_CONTROL | WRITE_DAC | FILE_READ_ATTRIBUTES | SYNCHRONIZE,
            FILE_OPEN,
            FILE_DIRECTORY_FILE,
            0,
            SHARE_ALL,
            None,
        )?;
        let handle = check_directory_handle(handle)?;
        if !is_adoptable_root_acl(handle.as_raw_handle())? {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "The path grants access to an unexpected Windows principal.",
            ));
        }
        let status = unsafe {
            SetSecurityInfo(
                handle.as_raw_handle(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                acl_storage.as_mut_ptr().cast(),
                std::ptr::null_mut(),
            )
        };
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        Ok(())
    }

    fn open_volume_root(root_prefix: &str) -> io::Result<StdFile> {
        let wide = wide_nul(root_prefix);
        // SAFETY: opens existing volume/share root with reparse point protection.
        let handle = unsafe {
            CreateFileW(
                wide.as_ptr(),
                DIRECTORY_WALK,
                SHARE_ALL,
                std::ptr::null_mut(),
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                std::ptr::null_mut(),
            )
        };
        let file = check_directory_handle(raw_file(handle)?)?;
        check_volume_root(&file)?;
        Ok(file)
    }

    fn no_alternate_streams(handle: Handle) -> io::Result<()> {
        let name_offset = std::mem::offset_of!(FileStreamInfo, stream_name);
        let mut requested = 64 * 1024usize;
        loop {
            let mut storage = vec![0u64; requested.div_ceil(8)];
            let size = (storage.len() * std::mem::size_of::<u64>()) as Dword;
            let ok = unsafe {
                GetFileInformationByHandleEx(
                    handle,
                    FILE_STREAM_INFO_CLASS,
                    storage.as_mut_ptr().cast(),
                    size,
                )
            };
            if ok == 0 {
                let error = io::Error::last_os_error();
                if error.raw_os_error() == Some(ERROR_MORE_DATA) && requested < 1024 * 1024 {
                    requested *= 2;
                    continue;
                }
                return Err(error);
            }
            let base = storage.as_ptr().cast::<u8>();
            let info = unsafe { &*base.cast::<FileStreamInfo>() };
            if info.next_entry_offset != 0 || info.stream_name_length != 14 {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "Alternate data streams are not permitted.",
                ));
            }
            let utf16 =
                unsafe { std::slice::from_raw_parts(base.add(name_offset).cast::<u16>(), 7) };
            if String::from_utf16_lossy(utf16) != "::$DATA" {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "Alternate data streams are not permitted.",
                ));
            }
            return Ok(());
        }
    }

    fn check_regular_file(file: &StdFile, single_link: bool) -> io::Result<()> {
        let attributes = reject_attribute_tag(file.as_raw_handle())?;
        if attributes & FILE_ATTRIBUTE_DIRECTORY != 0 {
            return Err(io::Error::new(
                io::ErrorKind::IsADirectory,
                "Expected a regular file, found a directory.",
            ));
        }
        if single_link && handle_info(file.as_raw_handle())?.number_of_links != 1 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "Hard-linked files are not permitted.",
            ));
        }
        Ok(())
    }

    fn mark_delete_on_close(file: &StdFile) -> io::Result<()> {
        let mut info = FileDispositionInfo { delete_file: 1 };
        let ok = unsafe {
            SetFileInformationByHandle(
                file.as_raw_handle(),
                FILE_DISPOSITION_INFO_CLASS,
                (&mut info as *mut FileDispositionInfo).cast(),
                std::mem::size_of::<FileDispositionInfo>() as Dword,
            )
        };
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    pub fn ensure_private_dir(
        path_raw: &str,
        spool_raw: &str,
        exclusive: bool,
    ) -> Result<(), String> {
        let path = normalize_windows_path(path_raw)?;
        let spool = normalize_windows_path(spool_raw)?;
        let spool_depth = ensure_under_spool(&path, &spool)?;

        let mut held = Vec::with_capacity(path.components.len() + 1);
        let root = open_volume_root(&path.root_prefix).map_err(|error| error.to_string())?;
        held.push(root);
        let mut creating_suffix = false;

        for (index, name) in path.components.iter().enumerate() {
            let is_last = index + 1 == path.components.len();
            let parent = held.last().expect("parent directory handle");
            let current = if index + 1 < spool_depth {
                let mut access = DIRECTORY_WALK;
                if creating_suffix {
                    access |= READ_CONTROL;
                }
                let raw = match nt_open_at_with(
                    parent,
                    name,
                    access,
                    FILE_OPEN,
                    FILE_DIRECTORY_FILE,
                    0,
                    SHARE_ALL,
                    None,
                ) {
                    Ok(raw) => raw,
                    Err(error) if error.kind() == io::ErrorKind::NotFound => {
                        creating_suffix = true;
                        access |= READ_CONTROL;
                        match with_private_security(true, |security| {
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
                        }) {
                            Ok(raw) => raw,
                            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => {
                                nt_open_at_with(
                                    parent,
                                    name,
                                    access,
                                    FILE_OPEN,
                                    FILE_DIRECTORY_FILE,
                                    0,
                                    SHARE_ALL,
                                    None,
                                )
                                .map_err(|open_err| open_err.to_string())?
                            }
                            Err(err) => return Err(err.to_string()),
                        }
                    }
                    Err(error) => return Err(error.to_string()),
                };
                let dir = check_directory_handle(raw).map_err(|error| error.to_string())?;
                if creating_suffix {
                    verify_private_acl(dir.as_raw_handle()).map_err(|error| error.to_string())?;
                }
                dir
            } else if index + 1 == spool_depth {
                let mut created = false;
                let dir = match nt_open_at_with(
                    parent,
                    name,
                    DIRECTORY_READ,
                    FILE_OPEN,
                    FILE_DIRECTORY_FILE,
                    0,
                    SHARE_ALL,
                    None,
                ) {
                    Ok(raw) => {
                        if exclusive && is_last {
                            return Err("The private directory name already exists.".to_owned());
                        }
                        check_directory_handle(raw).map_err(|error| error.to_string())?
                    }
                    Err(error) if error.kind() == io::ErrorKind::NotFound => {
                        let res = with_private_security(true, |security| {
                            nt_open_at_with(
                                parent,
                                name,
                                DIRECTORY_READ,
                                FILE_CREATE,
                                FILE_DIRECTORY_FILE,
                                FILE_ATTRIBUTE_DIRECTORY,
                                SHARE_ALL,
                                Some(security),
                            )
                        });
                        match res {
                            Ok(raw) => {
                                created = true;
                                check_directory_handle(raw).map_err(|err| err.to_string())?
                            }
                            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => {
                                if exclusive && is_last {
                                    return Err(
                                        "The private directory name already exists.".to_owned()
                                    );
                                }
                                let raw = nt_open_at_with(
                                    parent,
                                    name,
                                    DIRECTORY_READ,
                                    FILE_OPEN,
                                    FILE_DIRECTORY_FILE,
                                    0,
                                    SHARE_ALL,
                                    None,
                                )
                                .map_err(|open_err| open_err.to_string())?;
                                check_directory_handle(raw)
                                    .map_err(|open_err| open_err.to_string())?
                            }
                            Err(err) => return Err(err.to_string()),
                        }
                    }
                    Err(error) => return Err(error.to_string()),
                };
                if let Err(err) = verify_private_acl(dir.as_raw_handle()) {
                    if created || !is_adoptable_root_acl(dir.as_raw_handle()).unwrap_or(false) {
                        return Err(err.to_string());
                    }
                    drop(dir);
                    tighten_root_acl(parent, name)
                        .map_err(|tighten_err| tighten_err.to_string())?;
                    let reopened = nt_open_at_with(
                        parent,
                        name,
                        DIRECTORY_READ,
                        FILE_OPEN,
                        FILE_DIRECTORY_FILE,
                        0,
                        SHARE_ALL,
                        None,
                    )
                    .map_err(|open_err| open_err.to_string())?;
                    let reopened = check_directory_handle(reopened)
                        .map_err(|open_err| open_err.to_string())?;
                    verify_private_acl(reopened.as_raw_handle())
                        .map_err(|acl_err| acl_err.to_string())?;
                    reopened
                } else {
                    dir
                }
            } else if exclusive && is_last {
                let raw = with_private_security(true, |security| {
                    nt_open_at_with(
                        parent,
                        name,
                        DIRECTORY_READ,
                        FILE_CREATE,
                        FILE_DIRECTORY_FILE,
                        FILE_ATTRIBUTE_DIRECTORY,
                        SHARE_ALL,
                        Some(security),
                    )
                })
                .map_err(|error| {
                    if error.kind() == io::ErrorKind::AlreadyExists {
                        "The private directory name already exists.".to_owned()
                    } else {
                        error.to_string()
                    }
                })?;
                let dir = check_directory_handle(raw).map_err(|error| error.to_string())?;
                verify_private_acl(dir.as_raw_handle()).map_err(|error| error.to_string())?;
                dir
            } else {
                let raw = match nt_open_at_with(
                    parent,
                    name,
                    DIRECTORY_READ,
                    FILE_OPEN,
                    FILE_DIRECTORY_FILE,
                    0,
                    SHARE_ALL,
                    None,
                ) {
                    Ok(raw) => raw,
                    Err(error) if error.kind() == io::ErrorKind::NotFound => {
                        match with_private_security(true, |security| {
                            nt_open_at_with(
                                parent,
                                name,
                                DIRECTORY_READ,
                                FILE_CREATE,
                                FILE_DIRECTORY_FILE,
                                FILE_ATTRIBUTE_DIRECTORY,
                                SHARE_ALL,
                                Some(security),
                            )
                        }) {
                            Ok(raw) => raw,
                            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => {
                                nt_open_at_with(
                                    parent,
                                    name,
                                    DIRECTORY_READ,
                                    FILE_OPEN,
                                    FILE_DIRECTORY_FILE,
                                    0,
                                    SHARE_ALL,
                                    None,
                                )
                                .map_err(|open_err| open_err.to_string())?
                            }
                            Err(err) => return Err(err.to_string()),
                        }
                    }
                    Err(error) => return Err(error.to_string()),
                };
                let dir = check_directory_handle(raw).map_err(|error| error.to_string())?;
                verify_private_acl(dir.as_raw_handle()).map_err(|error| error.to_string())?;
                dir
            };
            held.push(current);
        }
        Ok(())
    }

    fn walk_existing_private_parent(
        parent: &NormalizedWindowsPath,
    ) -> Result<(Vec<StdFile>, StdFile), String> {
        let mut held = Vec::with_capacity(parent.components.len() + 1);
        let root = open_volume_root(&parent.root_prefix).map_err(|error| error.to_string())?;
        if parent.components.is_empty() {
            return Err("Publishing directly at a volume root is not permitted.".to_owned());
        }
        held.push(root);
        for (index, name) in parent.components.iter().enumerate() {
            let is_last = index + 1 == parent.components.len();
            let current_parent = held.last().expect("parent directory handle");
            let access = if is_last {
                DIRECTORY_WRITE
            } else {
                DIRECTORY_WALK
            };
            let raw = nt_open_at_with(
                current_parent,
                name,
                access,
                FILE_OPEN,
                FILE_DIRECTORY_FILE,
                0,
                SHARE_ALL,
                None,
            )
            .map_err(|error| error.to_string())?;
            let dir = check_directory_handle(raw).map_err(|error| error.to_string())?;
            if is_last {
                verify_private_acl(dir.as_raw_handle()).map_err(|error| error.to_string())?;
                return Ok((held, dir));
            }
            held.push(dir);
        }
        unreachable!("non-empty parent components")
    }

    struct TempFileCleanup {
        file: Option<StdFile>,
        committed: bool,
    }

    impl Drop for TempFileCleanup {
        fn drop(&mut self) {
            if !self.committed
                && let Some(ref file) = self.file
            {
                let _ = mark_delete_on_close(file);
            }
        }
    }

    pub fn private_publish(temp_raw: &str, dest_raw: &str, content: &[u8]) -> Result<(), String> {
        if content.len() > MAX_PRIVATE_PUBLISH_BYTES {
            return Err("Private publish payload exceeds maximum allowed size.".to_owned());
        }
        let temp = normalize_windows_path(temp_raw)?;
        let dest = normalize_windows_path(dest_raw)?;
        let (parent_path, temp_name, dest_name) = same_parent(&temp, &dest)?;
        let (_ancestors, parent_dir) = walk_existing_private_parent(&parent_path)?;

        match nt_open_at_with(
            &parent_dir,
            &temp_name,
            DELETE | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
            FILE_OPEN,
            FILE_NON_DIRECTORY_FILE,
            0,
            0,
            None,
        ) {
            Ok(existing_temp) => {
                check_regular_file(&existing_temp, true).map_err(|error| error.to_string())?;
                verify_owner(existing_temp.as_raw_handle()).map_err(|error| error.to_string())?;
                mark_delete_on_close(&existing_temp).map_err(|error| error.to_string())?;
                drop(existing_temp);
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.to_string()),
        }

        let created_temp = with_private_security(false, |security| {
            nt_open_at_with(
                &parent_dir,
                &temp_name,
                GENERIC_READ | GENERIC_WRITE | DELETE | READ_CONTROL | SYNCHRONIZE,
                FILE_CREATE,
                FILE_NON_DIRECTORY_FILE,
                FILE_ATTRIBUTE_NORMAL,
                0,
                Some(security),
            )
        })
        .map_err(|error| error.to_string())?;

        let mut guard = TempFileCleanup {
            file: Some(created_temp),
            committed: false,
        };
        {
            let file = guard.file.as_mut().expect("temp file");
            check_regular_file(file, true).map_err(|error| error.to_string())?;
            verify_private_acl(file.as_raw_handle()).map_err(|error| error.to_string())?;
            if !content.is_empty() {
                file.write_all(content).map_err(|error| error.to_string())?;
            }
            file.sync_all().map_err(|error| error.to_string())?;
        }

        match nt_open_at_with(
            &parent_dir,
            &dest_name,
            FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
            FILE_OPEN,
            FILE_NON_DIRECTORY_FILE,
            0,
            SHARE_ALL,
            None,
        ) {
            Ok(existing_dest) => {
                check_regular_file(&existing_dest, true).map_err(|error| error.to_string())?;
                verify_private_acl(existing_dest.as_raw_handle())
                    .map_err(|error| error.to_string())?;
                no_alternate_streams(existing_dest.as_raw_handle())
                    .map_err(|error| error.to_string())?;
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.to_string()),
        }

        let name: Vec<u16> = dest_name.encode_utf16().collect();
        let name_offset = std::mem::offset_of!(FileRenameInfo, file_name);
        let total = name_offset + name.len() * std::mem::size_of::<u16>();
        let mut storage = vec![0u64; total.div_ceil(8)];
        let info = storage.as_mut_ptr().cast::<FileRenameInfo>();
        // SAFETY: `storage` is 8-byte aligned and sized for `FileRenameInfo` + `name`.
        unsafe {
            (*info).replace_if_exists = 1;
            (*info).root_directory = parent_dir.as_raw_handle();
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
        let temp_handle = guard.file.as_ref().expect("temp file").as_raw_handle();
        // SAFETY: atomic RootDirectory-relative rename within verified private parent.
        let status = unsafe {
            NtSetInformationFile(
                temp_handle,
                &mut io_status,
                storage.as_mut_ptr().cast(),
                total as Dword,
                FILE_RENAME_INFORMATION_CLASS,
            )
        };
        if status < 0 {
            return Err(nt_error(status).to_string());
        }
        guard.committed = true;
        Ok(())
    }

    pub fn launch_hidden(application: &str, command_line: &str) -> Result<(), String> {
        let sys_root = std::env::var("SystemRoot").ok();
        validate_launch_hidden_args(application, command_line, sys_root.as_deref())?;
        let app_wide = wide_nul(application);
        let mut cmd_wide = wide_nul(command_line);
        // SAFETY: zero-initialized StartupInfoW with `cb` set to struct size.
        let mut startup: StartupInfoW = unsafe { std::mem::zeroed() };
        startup.cb = std::mem::size_of::<StartupInfoW>() as Dword;
        // SAFETY: zero-initialized ProcessInformation out struct.
        let mut process: ProcessInformation = unsafe { std::mem::zeroed() };
        // SAFETY: CreateProcessW mutates `cmd_wide` in place; handles are non-inherited.
        let ok = unsafe {
            CreateProcessW(
                app_wide.as_ptr(),
                cmd_wide.as_mut_ptr(),
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                0,
                CREATE_NO_WINDOW,
                std::ptr::null_mut(),
                std::ptr::null(),
                &mut startup,
                &mut process,
            )
        };
        if ok == 0 {
            return Err(io::Error::last_os_error().to_string());
        }
        // SAFETY: returned process and thread handles are immediately closed.
        unsafe {
            CloseHandle(process.h_thread);
            CloseHandle(process.h_process);
        }
        Ok(())
    }

    pub fn scoped_inventory(root_raw: &str, relative: &str, limit: i32) -> Result<String, String> {
        let (spool, segments, max_entries) =
            validate_scoped_inventory_args(root_raw, relative, limit)?;

        let mut held = Vec::with_capacity(spool.components.len() + segments.len() + 1);
        let root_dir = open_volume_root(&spool.root_prefix).map_err(|error| error.to_string())?;
        held.push(root_dir);

        let spool_depth = spool.components.len();
        for (index, name) in spool.components.iter().enumerate() {
            let is_spool = index + 1 == spool_depth;
            let parent = held.last().expect("parent directory handle");
            let access = if is_spool {
                DIRECTORY_READ
            } else {
                DIRECTORY_WALK
            };
            let share = if is_spool { FILE_SHARE_READ } else { SHARE_ALL };
            let raw = nt_open_at_with(
                parent,
                name,
                access,
                FILE_OPEN,
                FILE_DIRECTORY_FILE,
                0,
                share,
                None,
            )
            .map_err(|error| error.to_string())?;
            let dir = check_directory_handle(raw).map_err(|error| error.to_string())?;
            if is_spool {
                verify_private_acl(dir.as_raw_handle()).map_err(|error| error.to_string())?;
            }
            held.push(dir);
        }

        let mut target_full = spool.full.clone();
        for (index, segment) in segments.iter().enumerate() {
            let is_last = index + 1 == segments.len();
            target_full.push('\\');
            target_full.push_str(segment);
            let parent = held.last().expect("parent directory handle");
            let raw = match nt_open_at_with(
                parent,
                segment,
                DIRECTORY_READ,
                FILE_OPEN,
                FILE_DIRECTORY_FILE,
                0,
                FILE_SHARE_READ,
                None,
            ) {
                Ok(raw) => raw,
                Err(error) if is_last && error.kind() == io::ErrorKind::NotFound => {
                    return Ok("absent".to_owned());
                }
                Err(error) => return Err(error.to_string()),
            };
            let dir = check_directory_handle(raw).map_err(|error| error.to_string())?;
            verify_private_acl(dir.as_raw_handle()).map_err(|error| error.to_string())?;
            held.push(dir);
        }

        let target_dir = held.last().expect("target directory handle");
        let (_before_info, before_stamp) =
            file_stamp(target_dir.as_raw_handle()).map_err(|error| error.to_string())?;

        let mut lines = String::from("readable\n");
        let read_entries = std::fs::read_dir(&target_full).map_err(|error| error.to_string())?;
        let mut count = 0usize;
        for entry in read_entries {
            let entry = entry.map_err(|error| error.to_string())?;
            count += 1;
            if count > max_entries {
                return Err("Too many entries".to_owned());
            }
            let name_os = entry.file_name();
            let Some(name) = name_os.to_str() else {
                let raw_name = name_os.to_string_lossy();
                let _ = writeln!(&mut lines, "{} unsafe 0 0", hex_bytes(raw_name.as_bytes()));
                continue;
            };
            let name_hex = hex_bytes(name.as_bytes());
            let classified = (|| -> io::Result<(u64, String)> {
                let child = nt_open_at_with(
                    target_dir,
                    name,
                    FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE,
                    FILE_OPEN,
                    0,
                    0,
                    FILE_SHARE_READ,
                    None,
                )?;
                let attrs = reject_attribute_tag(child.as_raw_handle())?;
                if attrs & FILE_ATTRIBUTE_DIRECTORY != 0 {
                    return Err(io::Error::new(
                        io::ErrorKind::IsADirectory,
                        "directory entry",
                    ));
                }
                let (info, stamp) = file_stamp(child.as_raw_handle())?;
                if info.number_of_links != 1 {
                    return Err(io::Error::new(
                        io::ErrorKind::PermissionDenied,
                        "hard-linked entry",
                    ));
                }
                verify_private_acl(child.as_raw_handle())?;
                no_alternate_streams(child.as_raw_handle())?;
                let length = ((info.file_size_high as u64) << 32) | (info.file_size_low as u64);
                Ok((length, stamp))
            })();
            match classified {
                Ok((length, stamp)) => {
                    let _ = writeln!(&mut lines, "{name_hex} file {length} {stamp}");
                }
                Err(_) => {
                    let _ = writeln!(&mut lines, "{name_hex} unsafe 0 0");
                }
            }
        }

        let (_after_info, after_stamp) =
            file_stamp(target_dir.as_raw_handle()).map_err(|error| error.to_string())?;
        if after_stamp != before_stamp {
            return Err("Directory changed".to_owned());
        }
        Ok(lines)
    }

    #[cfg(test)]
    pub fn has_unexpected_acl(handle: Handle) -> bool {
        verify_private_acl(handle).is_err()
    }

    #[cfg(test)]
    pub fn raw_open_dir_for_test(path: &Path) -> io::Result<StdFile> {
        let wide: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
        let handle = unsafe {
            CreateFileW(
                wide.as_ptr(),
                DIRECTORY_READ,
                SHARE_ALL,
                std::ptr::null_mut(),
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                std::ptr::null_mut(),
            )
        };
        raw_file(handle)
    }

    #[cfg(test)]
    pub fn is_tightened_dacl(path: &Path) -> io::Result<bool> {
        let file = raw_open_dir_for_test(path)?;
        Ok(verify_private_acl(file.as_raw_handle()).is_ok())
    }

    #[cfg(test)]
    pub fn set_shared_users_acl_for_test(path: &Path) -> io::Result<()> {
        let user = current_user_sid()?;
        let users_sid = Sid2 {
            revision: 1,
            sub_authority_count: 2,
            identifier_authority: [0, 0, 0, 0, 0, 5],
            sub_authority: [32, 545],
        };
        let size = 8 + (8 + user.len()) + (8 + std::mem::size_of::<Sid2>()) + 32;
        let mut storage = vec![0u64; size.div_ceil(8)];
        let acl = storage.as_mut_ptr().cast::<c_void>();
        if unsafe { InitializeAcl(acl, size as Dword, ACL_REVISION) } == 0 {
            return Err(io::Error::last_os_error());
        }
        if unsafe {
            AddAccessAllowedAceEx(
                acl,
                ACL_REVISION,
                OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE,
                FILE_ALL_ACCESS,
                user.as_ptr().cast_mut().cast(),
            )
        } == 0
            || unsafe {
                AddAccessAllowedAceEx(
                    acl,
                    ACL_REVISION,
                    0,
                    GENERIC_READ,
                    (&raw const users_sid).cast_mut().cast(),
                )
            } == 0
        {
            return Err(io::Error::last_os_error());
        }
        let wide: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
        let handle = unsafe {
            CreateFileW(
                wide.as_ptr(),
                READ_CONTROL | WRITE_DAC,
                SHARE_ALL,
                std::ptr::null_mut(),
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                std::ptr::null_mut(),
            )
        };
        let file = raw_file(handle)?;
        let status = unsafe {
            SetSecurityInfo(
                file.as_raw_handle(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                acl,
                std::ptr::null_mut(),
            )
        };
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        Ok(())
    }
}

#[cfg(windows)]
pub use native::{
    ensure_private_dir, launch_hidden, private_publish, process_identity, scoped_inventory,
};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_pid_accepts_self_empty_and_u32_range() {
        assert_eq!(parse_pid_arg(""), Ok(None));
        assert_eq!(parse_pid_arg("self"), Ok(None));
        assert_eq!(parse_pid_arg("1"), Ok(Some(1)));
        assert_eq!(parse_pid_arg("4294967295"), Ok(Some(u32::MAX)));
        for bad in [
            "0",
            "00",
            "-1",
            "+1",
            " 1",
            "12a",
            "4294967296",
            "99999999999",
        ] {
            assert!(parse_pid_arg(bad).is_err(), "expected error for {bad:?}");
        }
    }

    #[test]
    fn normalize_windows_path_validates_dos_unc_traversal_and_reserved_names() {
        let dos = normalize_windows_path(r"c:/Users/albert/./AppData/../spool\instances")
            .expect("valid DOS path");
        assert_eq!(dos.root_prefix, r"C:\");
        assert_eq!(
            dos.components,
            vec!["Users", "albert", "spool", "instances"]
        );
        assert_eq!(dos.full, r"C:\Users\albert\spool\instances");

        let unc = normalize_windows_path(r"\\fileserver\share/dir/sub").expect("valid UNC path");
        assert_eq!(unc.root_prefix, r"\\fileserver\share\");
        assert_eq!(unc.components, vec!["dir", "sub"]);
        assert_eq!(unc.full, r"\\fileserver\share\dir\sub");

        for bad in [
            "",
            "relative\\path",
            "C:relative",
            r"\\?\C:\Users",
            r"\\.\pipe\test",
            r"\\server",
            r"C:\..\escape",
            r"C:\spool\CON",
            r"C:\spool\nul.json",
            r"C:\spool\com1 .txt",
            "C:\\spool\\COM\u{00B2}",
            r"C:\spool\LPT9.log",
            r"C:\spool\trailing.",
            r"C:\spool\trailing ",
            r"C:\spool\file:stream",
            "C:\\spool\\bad\0leaf",
        ] {
            assert!(
                normalize_windows_path(bad).is_err(),
                "expected rejection for {bad:?}"
            );
        }
    }

    #[test]
    fn ensure_under_spool_checks_case_insensitively_and_rejects_escapes() {
        let spool = normalize_windows_path(r"C:\Users\Albert\.mcp-reaper\bridge").unwrap();
        let exact = normalize_windows_path(r"c:\users\albert\.mcp-reaper\bridge").unwrap();
        assert_eq!(ensure_under_spool(&exact, &spool), Ok(4));

        let child =
            normalize_windows_path(r"C:\Users\albert\.mcp-reaper\bridge\instances\1111\jobs")
                .unwrap();
        assert_eq!(ensure_under_spool(&child, &spool), Ok(4));

        let prefix_trick =
            normalize_windows_path(r"C:\Users\albert\.mcp-reaper\bridge2\jobs").unwrap();
        assert!(ensure_under_spool(&prefix_trick, &spool).is_err());

        let outside = normalize_windows_path(r"D:\Users\albert\.mcp-reaper\bridge\jobs").unwrap();
        assert!(ensure_under_spool(&outside, &spool).is_err());

        let volume_root = normalize_windows_path(r"C:\").unwrap();
        assert!(ensure_under_spool(&child, &volume_root).is_err());
    }

    #[test]
    fn same_parent_requires_shared_directory_and_distinct_leaf_names() {
        let temp = normalize_windows_path(r"C:\spool\instances\1111.json.tmp").unwrap();
        let dest = normalize_windows_path(r"c:\spool\instances\1111.json").unwrap();
        let (parent, t, d) = same_parent(&temp, &dest).expect("shared parent");
        assert_eq!(parent.full, r"C:\spool\instances");
        assert_eq!(t, "1111.json.tmp");
        assert_eq!(d, "1111.json");

        let other = normalize_windows_path(r"C:\spool\other\1111.json").unwrap();
        assert!(same_parent(&temp, &other).is_err());

        let same = normalize_windows_path(r"C:\spool\instances\1111.JSON").unwrap();
        assert!(same_parent(&dest, &same).is_err());
    }

    #[test]
    fn validate_launch_hidden_args_enforces_exact_powershell_prefix() {
        let app = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe";
        let valid = format!(
            "{app} -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File \"C:\\spool\\bridge-fs-supervisor.ps1\""
        );
        assert!(validate_launch_hidden_args(app, &valid, Some(r"C:\Windows")).is_ok());

        let lower_app = r"c:\windows\system32\windowspowershell\v1.0\powershell.exe";
        assert!(validate_launch_hidden_args(lower_app, &valid, Some(r"C:\Windows")).is_ok());

        assert!(
            validate_launch_hidden_args(
                r"C:\Windows\System32\cmd.exe",
                &valid,
                Some(r"C:\Windows")
            )
            .is_err()
        );
        assert!(
            validate_launch_hidden_args(app, &format!("{app} -Command calc"), Some(r"C:\Windows"))
                .is_err()
        );
        assert!(
            validate_launch_hidden_args(
                app,
                &format!("{app} -NoProfile -NonInteractive -WindowStyle HiddenEvil"),
                Some(r"C:\Windows")
            )
            .is_err()
        );
    }

    #[test]
    fn validate_scoped_inventory_args_checks_relative_bounds_and_safety() {
        let root = r"C:\Users\worker\.mcp-reaper\bridge";
        let (spool, segments, limit) =
            validate_scoped_inventory_args(root, "instances/1111/native-scripts", 512)
                .expect("valid relative path");
        assert_eq!(spool.full, root);
        assert_eq!(segments, vec!["instances", "1111", "native-scripts"]);
        assert_eq!(limit, 512);

        for bad_rel in [
            "",
            "/instances",
            "instances/",
            "instances//1111",
            r"instances\1111",
            "instances/../secret",
            "instances/./1111",
            "instances/CON",
            "instances/file:stream",
        ] {
            assert!(
                validate_scoped_inventory_args(root, bad_rel, 64).is_err(),
                "expected rejection for {bad_rel:?}"
            );
        }
        assert!(validate_scoped_inventory_args(root, "instances", 0).is_err());
        assert!(validate_scoped_inventory_args(root, "instances", 65537).is_err());
        assert!(validate_scoped_inventory_args(r"C:\", "instances", 64).is_err());
    }

    #[cfg(windows)]
    #[test]
    fn native_windows_process_identity_private_dir_publish_and_launch() {
        use std::os::windows::io::AsRawHandle;
        use std::process::{Command, Stdio};
        use std::time::{SystemTime, UNIX_EPOCH};

        let (ok, self_info) = process_identity("self");
        assert!(ok, "{self_info}");
        let parts: Vec<&str> = self_info.split('\t').collect();
        assert_eq!(parts.len(), 4, "{self_info}");
        assert_eq!(parts[0], "alive");
        assert_eq!(parts[1], std::process::id().to_string());
        assert!(parts[2].parse::<u64>().unwrap() > 0);
        assert_eq!(parts[3], "windows-creation-handle");

        let exited = Command::new("cmd")
            .args(["/C", "exit", "0"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn cmd")
            .wait_with_output()
            .expect("wait cmd");
        assert!(exited.status.success());

        let mut child = Command::new("cmd")
            .args(["/C", "ping -n 30 127.0.0.1 >NUL"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("spawn sleep");
        let child_pid = child.id().to_string();
        let (child_ok, child_info) = process_identity(&child_pid);
        assert!(child_ok, "{child_info}");
        let _ = child.kill();
        let _ = child.wait();
        let (dead_ok, dead_info) = process_identity(&child_pid);
        assert!(!dead_ok, "{dead_info}");
        assert_eq!(dead_info, "absent");

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let base = std::env::temp_dir().join(format!(
            "reaper_mcp_reaper_win_test_{}_{}",
            std::process::id(),
            stamp
        ));
        let spool = base.join("spool");
        let jobs = spool.join("instances").join("1111").join("jobs");
        ensure_private_dir(jobs.to_str().unwrap(), spool.to_str().unwrap(), false)
            .expect("create private jobs dir");
        assert!(native::is_tightened_dacl(&spool).unwrap());
        assert!(native::is_tightened_dacl(&jobs).unwrap());

        let exclusive_dir = spool.join("exclusive");
        ensure_private_dir(
            exclusive_dir.to_str().unwrap(),
            spool.to_str().unwrap(),
            true,
        )
        .expect("create exclusive dir");
        assert!(
            ensure_private_dir(
                exclusive_dir.to_str().unwrap(),
                spool.to_str().unwrap(),
                true
            )
            .is_err()
        );

        // Shared ACL on root must be rejected WITHOUT modifying its ACL.
        let shared = base.join("shared");
        std::fs::create_dir_all(&shared).unwrap();
        native::set_shared_users_acl_for_test(&shared).unwrap();
        let shared_dir = native::raw_open_dir_for_test(&shared).unwrap();
        assert!(native::has_unexpected_acl(shared_dir.as_raw_handle()));
        drop(shared_dir);
        assert!(
            ensure_private_dir(shared.to_str().unwrap(), shared.to_str().unwrap(), false).is_err()
        );
        let shared_dir = native::raw_open_dir_for_test(&shared).unwrap();
        assert!(native::has_unexpected_acl(shared_dir.as_raw_handle()));
        drop(shared_dir);

        // Private publish create + atomic replace.
        let temp = jobs.join("record.json.tmp");
        let dest = jobs.join("record.json");
        private_publish(temp.to_str().unwrap(), dest.to_str().unwrap(), b"{\"v\":1}")
            .expect("initial private publish");
        assert_eq!(std::fs::read(&dest).unwrap(), b"{\"v\":1}");
        assert!(!temp.exists());
        private_publish(temp.to_str().unwrap(), dest.to_str().unwrap(), b"{\"v\":2}")
            .expect("replace private publish");
        assert_eq!(std::fs::read(&dest).unwrap(), b"{\"v\":2}");

        assert_eq!(
            scoped_inventory(spool.to_str().unwrap(), "instances/1111/missing", 64).unwrap(),
            "absent"
        );
        let subdir = jobs.join("sub");
        ensure_private_dir(subdir.to_str().unwrap(), spool.to_str().unwrap(), false)
            .expect("create nested private dir");
        let listing = scoped_inventory(spool.to_str().unwrap(), "instances/1111/jobs", 64).unwrap();
        let mut lines = listing.lines();
        assert_eq!(lines.next(), Some("readable"));
        let mut seen_record = false;
        let mut seen_subdir = false;
        for line in lines {
            if line.starts_with("7265636f72642e6a736f6e ") {
                let parts: Vec<&str> = line.split(' ').collect();
                assert_eq!(parts[1], "file", "{line}");
                assert_eq!(parts[2], "7", "{line}");
                assert_eq!(parts[3].split(':').count(), 12, "{line}");
                seen_record = true;
            } else if line.starts_with("737562 ") {
                assert_eq!(line, "737562 unsafe 0 0");
                seen_subdir = true;
            }
        }
        assert!(seen_record && seen_subdir, "{listing}");
        assert!(scoped_inventory(spool.to_str().unwrap(), "../shared", 64).is_err());

        let _ = std::fs::remove_dir_all(&base);
    }
}
