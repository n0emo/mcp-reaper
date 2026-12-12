//! Bootstrap extension shipped in the universal mcp-reaper ReaperPkg.
//!
//! REAPER packages have no post-install hook, so this small extension runs on
//! the next REAPER launch. It only prepares and starts the installed bridge:
//!
//! * makes `Scripts/mcp-reaper/bin/mcp-reaper` executable on macOS/Linux,
//! * starts `Scripts/mcp-reaper/mcp_reaper_bridge.lua` once the main loop runs,
//!   unless autostart was explicitly disabled,
//! * registers the "MCP REAPER" actions in the Main section.
//!
//! The MCP server, bridge protocol and worker verification are unchanged; the
//! extension never executes the server binary itself.

use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicPtr, Ordering};

const REAPER_PLUGIN_VERSION: c_int = 0x20E;
const EXT_SECTION: &CStr = c"mcp-reaper";
const AUTOSTART_KEY: &CStr = c"autostart";
const BRIDGE_ENTRY: &str = "mcp_reaper_bridge.lua";
const SHOW_PATH_SCRIPT: &str = "mcp_reaper_show_executable_path.lua";
#[cfg(windows)]
const EXECUTABLE: &str = "mcp-reaper.exe";
#[cfg(windows)]
const STAGED_EXECUTABLE: &str = "mcp-reaper.bin";
#[cfg(not(windows))]
const EXECUTABLE: &str = "mcp-reaper";

#[repr(C)]
pub struct ReaperPluginInfo {
    caller_version: c_int,
    hwnd_main: *mut c_void,
    register: Option<unsafe extern "C" fn(*const c_char, *mut c_void) -> c_int>,
    get_func: Option<unsafe extern "C" fn(*const c_char) -> *mut c_void>,
}

#[repr(C)]
struct CustomActionRegister {
    section: c_int,
    id: *const c_char,
    name: *const c_char,
    extra: *mut c_void,
}

#[repr(transparent)]
struct StaticAction(CustomActionRegister);

// SAFETY: StaticAction only holds immutable static C strings and a null pointer.
unsafe impl Sync for StaticAction {}

static SHOW_PATH_ACTION: StaticAction = StaticAction(CustomActionRegister {
    section: 0,
    id: c"MCP_REAPER_SHOW_EXECUTABLE_PATH".as_ptr(),
    name: c"MCP REAPER: Show executable path".as_ptr(),
    extra: std::ptr::null_mut(),
});

static START_BRIDGE_ACTION: StaticAction = StaticAction(CustomActionRegister {
    section: 0,
    id: c"MCP_REAPER_START_BRIDGE".as_ptr(),
    name: c"MCP REAPER: Start bridge".as_ptr(),
    extra: std::ptr::null_mut(),
});

static TOGGLE_AUTOSTART_ACTION: StaticAction = StaticAction(CustomActionRegister {
    section: 0,
    id: c"MCP_REAPER_TOGGLE_AUTOSTART".as_ptr(),
    name: c"MCP REAPER: Toggle bridge autostart".as_ptr(),
    extra: std::ptr::null_mut(),
});

type RegisterFn = unsafe extern "C" fn(*const c_char, *mut c_void) -> c_int;
type GetResourcePathFn = unsafe extern "C" fn() -> *const c_char;
type AddRemoveReaScriptFn = unsafe extern "C" fn(bool, c_int, *const c_char, bool) -> c_int;
type MainOnCommandFn = unsafe extern "C" fn(c_int, c_int);
type GetExtStateFn = unsafe extern "C" fn(*const c_char, *const c_char) -> *const c_char;
type SetExtStateFn = unsafe extern "C" fn(*const c_char, *const c_char, *const c_char, bool);
type DeleteExtStateFn = unsafe extern "C" fn(*const c_char, *const c_char, bool);
type ShowConsoleMsgFn = unsafe extern "C" fn(*const c_char);

static REGISTER: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());
static GET_RESOURCE_PATH: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());
static ADD_REMOVE_REASCRIPT: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());
static MAIN_ON_COMMAND: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());
static GET_EXT_STATE: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());
static SET_EXT_STATE: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());
static DELETE_EXT_STATE: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());
static SHOW_CONSOLE_MSG: AtomicPtr<c_void> = AtomicPtr::new(std::ptr::null_mut());

static SHOW_PATH_COMMAND: AtomicI32 = AtomicI32::new(0);
static START_BRIDGE_COMMAND: AtomicI32 = AtomicI32::new(0);
static TOGGLE_AUTOSTART_COMMAND: AtomicI32 = AtomicI32::new(0);
static TIMER_REGISTERED: AtomicBool = AtomicBool::new(false);
static STARTED: AtomicBool = AtomicBool::new(false);

macro_rules! api {
    ($slot:ident, $ty:ty) => {{
        let pointer = $slot.load(Ordering::Acquire);
        if pointer.is_null() {
            None
        } else {
            // SAFETY: the slot only stores pointers returned by REAPER's
            // GetFunc for the named API, whose C signature matches `$ty`.
            Some(unsafe { std::mem::transmute::<*mut c_void, $ty>(pointer) })
        }
    }};
}

fn console(message: &str) {
    let Some(show) = api!(SHOW_CONSOLE_MSG, ShowConsoleMsgFn) else {
        return;
    };
    if let Ok(text) = CString::new(format!("mcp-reaper: {message}\n")) {
        // SAFETY: valid NUL-terminated string for the duration of the call.
        unsafe { show(text.as_ptr()) };
    }
}

fn resource_directory() -> Option<PathBuf> {
    let get = api!(GET_RESOURCE_PATH, GetResourcePathFn)?;
    // SAFETY: REAPER returns a NUL-terminated UTF-8 string it owns.
    let raw = unsafe { get() };
    if raw.is_null() {
        return None;
    }
    let text = unsafe { CStr::from_ptr(raw) }.to_str().ok()?;
    if text.is_empty() {
        return None;
    }
    Some(PathBuf::from(text))
}

fn install_directory() -> Option<PathBuf> {
    Some(resource_directory()?.join("Scripts").join("mcp-reaper"))
}

fn autostart_enabled() -> bool {
    let Some(get) = api!(GET_EXT_STATE, GetExtStateFn) else {
        return true;
    };
    // SAFETY: static NUL-terminated keys; REAPER returns a string it owns.
    let raw = unsafe { get(EXT_SECTION.as_ptr(), AUTOSTART_KEY.as_ptr()) };
    if raw.is_null() {
        return true;
    }
    let value = unsafe { CStr::from_ptr(raw) }.to_bytes();
    !matches!(value, b"0" | b"off" | b"false" | b"disabled")
}

fn set_autostart(enabled: bool) {
    if enabled {
        if let Some(delete) = api!(DELETE_EXT_STATE, DeleteExtStateFn) {
            // SAFETY: static NUL-terminated keys.
            unsafe { delete(EXT_SECTION.as_ptr(), AUTOSTART_KEY.as_ptr(), true) };
        }
    } else if let Some(set) = api!(SET_EXT_STATE, SetExtStateFn) {
        // SAFETY: static NUL-terminated keys and value.
        unsafe {
            set(
                EXT_SECTION.as_ptr(),
                AUTOSTART_KEY.as_ptr(),
                c"off".as_ptr(),
                true,
            )
        };
    }
}

/// Adds owner/group/other execute bits wherever the matching read bit is set.
/// Native ZIP extraction does not preserve POSIX modes, and the bridge's worker
/// verifier and MCP clients both need a runnable regular file.
#[cfg(unix)]
fn ensure_executable(path: &std::path::Path) -> Result<bool, String> {
    use std::os::unix::fs::PermissionsExt;
    let metadata = std::fs::symlink_metadata(path)
        .map_err(|error| format!("cannot inspect {}: {error}", path.display()))?;
    if !metadata.file_type().is_file() {
        return Err(format!("{} is not a regular file", path.display()));
    }
    let mode = metadata.permissions().mode() & 0o777;
    let wanted = (mode & !0o022) | 0o100 | ((mode & 0o044) >> 2);
    if wanted == mode {
        return Ok(false);
    }
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(wanted))
        .map_err(|error| format!("cannot make {} executable: {error}", path.display()))?;
    let updated = std::fs::symlink_metadata(path)
        .map_err(|error| format!("cannot inspect {}: {error}", path.display()))?;
    if updated.permissions().mode() & 0o100 == 0 {
        return Err(format!("{} is still not executable", path.display()));
    }
    Ok(true)
}

#[cfg(unix)]
fn strip_group_other_write(path: &std::path::Path) {
    use std::os::unix::fs::PermissionsExt;
    let Ok(metadata) = std::fs::symlink_metadata(path) else {
        return;
    };
    if metadata.file_type().is_symlink() {
        return;
    }
    let mode = metadata.permissions().mode() & 0o777;
    if mode & 0o022 != 0 {
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode & !0o022));
    }
}

#[cfg(not(unix))]
fn strip_group_other_write(_path: &std::path::Path) {}

#[cfg(not(unix))]
fn ensure_executable(path: &std::path::Path) -> Result<bool, String> {
    let metadata = std::fs::symlink_metadata(path)
        .map_err(|error| format!("cannot inspect {}: {error}", path.display()))?;
    if !metadata.file_type().is_file() {
        return Err(format!("{} is not a regular file", path.display()));
    }
    Ok(false)
}

fn run_script(name: &str, keep_registered: bool) -> bool {
    let Some(directory) = install_directory() else {
        console("the REAPER resource directory is unavailable.");
        return false;
    };
    let script = directory.join(name);
    if !script.is_file() {
        console(&format!(
            "{} is missing; reinstall the mcp-reaper ReaperPkg.",
            script.display()
        ));
        return false;
    }
    let (Some(add), Some(run)) = (
        api!(ADD_REMOVE_REASCRIPT, AddRemoveReaScriptFn),
        api!(MAIN_ON_COMMAND, MainOnCommandFn),
    ) else {
        console("this REAPER version does not expose the script APIs.");
        return false;
    };
    let Some(text) = script.to_str().and_then(|text| CString::new(text).ok()) else {
        console("the script path is not valid UTF-8.");
        return false;
    };
    // SAFETY: valid NUL-terminated path; section 0 is the Main section.
    let command = unsafe { add(true, 0, text.as_ptr(), keep_registered) };
    if command <= 0 {
        console(&format!("REAPER could not register {}.", script.display()));
        return false;
    }
    // SAFETY: command ID returned by REAPER for the registered script.
    unsafe { run(command, 0) };
    if !keep_registered {
        // SAFETY: remove temporary registration so the synchronous helper
        // does not duplicate the extension action in the Action List.
        unsafe { add(false, 0, text.as_ptr(), false) };
    }
    true
}

#[cfg(any(windows, test))]
fn materialize_staged_executable(
    staged: &std::path::Path,
    executable: &std::path::Path,
) -> Result<bool, String> {
    let metadata = match std::fs::symlink_metadata(staged) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(format!("cannot inspect {}: {error}", staged.display())),
    };
    if !metadata.file_type().is_file() {
        return Err(format!("{} is not a regular file", staged.display()));
    }
    std::fs::rename(staged, executable).map_err(|error| {
        format!(
            "cannot install {} to {}: {error}",
            staged.display(),
            executable.display()
        )
    })?;
    Ok(true)
}

fn prepare_executable() -> bool {
    let Some(resource) = resource_directory() else {
        return false;
    };
    let scripts = resource.join("Scripts");
    let directory = scripts.join("mcp-reaper");
    let bin = directory.join("bin");
    strip_group_other_write(&scripts);
    strip_group_other_write(&directory);
    strip_group_other_write(&bin);
    strip_group_other_write(&directory.join("artifact-worker.json"));
    if let Ok(entries) = std::fs::read_dir(&directory) {
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().and_then(|ext| ext.to_str()) == Some("lua") {
                strip_group_other_write(&path);
            }
        }
    }
    let executable = bin.join(EXECUTABLE);
    #[cfg(windows)]
    if let Err(error) = materialize_staged_executable(&bin.join(STAGED_EXECUTABLE), &executable) {
        console(&error);
        return false;
    }
    if !executable.exists() && std::fs::symlink_metadata(&executable).is_err() {
        console(&format!(
            "{} is missing; reinstall the mcp-reaper ReaperPkg for this platform.",
            executable.display()
        ));
        return false;
    }
    if let Err(error) = ensure_executable(&executable) {
        console(&error);
        return false;
    }
    true
}

fn start_bridge() {
    // The bridge relaunches itself in place (set_action_options) and newer
    // copies take over its spool, so a startup block from an earlier manual
    // installation cannot leave two bridges running.
    run_script(BRIDGE_ENTRY, true);
}

extern "C" fn startup_timer() {
    if STARTED.swap(true, Ordering::AcqRel) {
        return;
    }
    if let Some(register) = api!(REGISTER, RegisterFn) {
        if TIMER_REGISTERED.swap(false, Ordering::AcqRel) {
            // SAFETY: unregisters the same callback registered below.
            unsafe { register(c"-timer".as_ptr(), startup_timer as *mut c_void) };
        }
    }
    if prepare_executable() && autostart_enabled() {
        start_bridge();
    }
}

#[repr(C)]
struct KbdSectionInfo {
    unique_id: c_int,
}

fn dispatch_command(command: c_int) -> bool {
    if command <= 0 {
        return false;
    }
    if command == SHOW_PATH_COMMAND.load(Ordering::Relaxed) {
        if prepare_executable() {
            run_script(SHOW_PATH_SCRIPT, false);
        }
        true
    } else if command == START_BRIDGE_COMMAND.load(Ordering::Relaxed) {
        if prepare_executable() {
            start_bridge();
        }
        true
    } else if command == TOGGLE_AUTOSTART_COMMAND.load(Ordering::Relaxed) {
        let enabled = !autostart_enabled();
        set_autostart(enabled);
        console(if enabled {
            "the bridge will start automatically with REAPER."
        } else {
            "automatic bridge startup is disabled."
        });
        true
    } else {
        false
    }
}

extern "C" fn hook_command(command: c_int, _flag: c_int) -> bool {
    dispatch_command(command)
}

extern "C" fn hook_command2(
    sec: *mut KbdSectionInfo,
    command: c_int,
    _val: c_int,
    _val2: c_int,
    _relmode: c_int,
    _hwnd: *mut c_void,
) -> bool {
    // Actions are registered in the Main section (`unique_id == 0`).
    // SAFETY: when non-null, REAPER passes a valid `KbdSectionInfo` whose first field is `unique_id`.
    if !sec.is_null() && unsafe { (*sec).unique_id } != 0 {
        return false;
    }
    dispatch_command(command)
}

extern "C" fn toggle_state(command: c_int) -> c_int {
    if command > 0 && command == TOGGLE_AUTOSTART_COMMAND.load(Ordering::Relaxed) {
        autostart_enabled() as c_int
    } else {
        -1
    }
}

fn register_action(register: RegisterFn, action: &'static StaticAction) -> c_int {
    // SAFETY: documented custom_action registration with a static struct.
    unsafe {
        register(
            c"custom_action".as_ptr(),
            (&action.0 as *const CustomActionRegister).cast_mut().cast(),
        )
    }
}

fn unregister_action(register: RegisterFn, action: &'static StaticAction) {
    // SAFETY: documented -custom_action unregistration with the same static struct.
    unsafe {
        register(
            c"-custom_action".as_ptr(),
            (&action.0 as *const CustomActionRegister).cast_mut().cast(),
        );
    }
}

fn load_api(info: &ReaperPluginInfo) {
    let Some(get) = info.get_func else {
        return;
    };
    let load = |slot: &AtomicPtr<c_void>, name: &CStr| {
        // SAFETY: GetFunc takes a NUL-terminated API name.
        slot.store(unsafe { get(name.as_ptr()) }, Ordering::Release);
    };
    load(&GET_RESOURCE_PATH, c"GetResourcePath");
    load(&ADD_REMOVE_REASCRIPT, c"AddRemoveReaScript");
    load(&MAIN_ON_COMMAND, c"Main_OnCommand");
    load(&GET_EXT_STATE, c"GetExtState");
    load(&SET_EXT_STATE, c"SetExtState");
    load(&DELETE_EXT_STATE, c"DeleteExtState");
    load(&SHOW_CONSOLE_MSG, c"ShowConsoleMsg");
}

/// # Safety
///
/// Called by REAPER with its plug-in info record on load and with null on unload.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ReaperPluginEntry(
    _instance: *mut c_void,
    info: *mut ReaperPluginInfo,
) -> c_int {
    if info.is_null() {
        if let Some(register) = api!(REGISTER, RegisterFn) {
            if TIMER_REGISTERED.swap(false, Ordering::AcqRel) {
                // SAFETY: unregisters the callback registered on load.
                unsafe { register(c"-timer".as_ptr(), startup_timer as *mut c_void) };
            }
            // SAFETY: unregisters hooks and custom actions registered on load.
            unsafe {
                register(c"-hookcommand".as_ptr(), hook_command as *mut c_void);
                register(c"-hookcommand2".as_ptr(), hook_command2 as *mut c_void);
                register(c"-toggleaction".as_ptr(), toggle_state as *mut c_void);
            }
            if SHOW_PATH_COMMAND.swap(0, Ordering::AcqRel) > 0 {
                unregister_action(register, &SHOW_PATH_ACTION);
            }
            if START_BRIDGE_COMMAND.swap(0, Ordering::AcqRel) > 0 {
                unregister_action(register, &START_BRIDGE_ACTION);
            }
            if TOGGLE_AUTOSTART_COMMAND.swap(0, Ordering::AcqRel) > 0 {
                unregister_action(register, &TOGGLE_AUTOSTART_ACTION);
            }
        }
        return 0;
    }
    // SAFETY: REAPER passes a valid record for the duration of this call.
    let info = unsafe { &*info };
    if info.caller_version != REAPER_PLUGIN_VERSION {
        return 0;
    }
    let Some(register) = info.register else {
        return 0;
    };
    REGISTER.store(register as *mut c_void, Ordering::Release);
    load_api(info);

    SHOW_PATH_COMMAND.store(
        register_action(register, &SHOW_PATH_ACTION),
        Ordering::Relaxed,
    );
    START_BRIDGE_COMMAND.store(
        register_action(register, &START_BRIDGE_ACTION),
        Ordering::Relaxed,
    );
    TOGGLE_AUTOSTART_COMMAND.store(
        register_action(register, &TOGGLE_AUTOSTART_ACTION),
        Ordering::Relaxed,
    );
    // SAFETY: documented hook registrations with matching callback signatures.
    unsafe {
        register(c"hookcommand".as_ptr(), hook_command as *mut c_void);
        register(c"hookcommand2".as_ptr(), hook_command2 as *mut c_void);
        register(c"toggleaction".as_ptr(), toggle_state as *mut c_void);
        TIMER_REGISTERED.store(true, Ordering::Release);
        register(c"timer".as_ptr(), startup_timer as *mut c_void);
    }
    1
}

#[cfg(test)]
mod tests {
    use super::{
        KbdSectionInfo, TOGGLE_AUTOSTART_COMMAND, ensure_executable, hook_command2,
        materialize_staged_executable,
    };
    use std::sync::atomic::Ordering;

    #[test]
    fn regular_file_gets_execute_permission_and_is_idempotent() {
        let dir = std::env::temp_dir().join(format!(
            "reaper_mcp_reaper_test_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("clock")
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        let file = dir.join("mcp-reaper");
        std::fs::write(&file, b"binary").expect("write file");

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o664))
                .expect("set group-writable non-executable mode");
            assert_eq!(ensure_executable(&file), Ok(true));
            let mode = std::fs::symlink_metadata(&file)
                .expect("stat file")
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(mode, 0o755);
            assert_eq!(ensure_executable(&file), Ok(false));

            std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o644))
                .expect("set non-executable mode");
            assert_eq!(ensure_executable(&file), Ok(true));
            let mode = std::fs::symlink_metadata(&file)
                .expect("stat file")
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(mode, 0o755);

            let link = dir.join("link");
            std::os::unix::fs::symlink(&file, &link).expect("create symlink");
            assert!(ensure_executable(&link).is_err());
        }

        #[cfg(not(unix))]
        {
            assert_eq!(ensure_executable(&file), Ok(false));
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn staged_binary_materializes_and_replaces_existing_executable() {
        let dir = std::env::temp_dir().join(format!(
            "reaper_mcp_reaper_stage_test_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("clock")
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).expect("create temp dir");
        let staged = dir.join("mcp-reaper.bin");
        let executable = dir.join("mcp-reaper.exe");

        assert_eq!(
            materialize_staged_executable(&staged, &executable),
            Ok(false)
        );

        std::fs::write(&staged, b"v1").expect("write v1 staged");
        assert_eq!(
            materialize_staged_executable(&staged, &executable),
            Ok(true)
        );
        assert!(!staged.exists());
        assert_eq!(std::fs::read(&executable).expect("read v1"), b"v1");

        std::fs::write(&staged, b"v2").expect("write v2 staged");
        assert_eq!(
            materialize_staged_executable(&staged, &executable),
            Ok(true)
        );
        assert!(!staged.exists());
        assert_eq!(std::fs::read(&executable).expect("read v2"), b"v2");

        #[cfg(unix)]
        {
            let target = dir.join("other");
            std::fs::write(&target, b"x").expect("write target");
            std::os::unix::fs::symlink(&target, &staged).expect("symlink staged");
            assert!(materialize_staged_executable(&staged, &executable).is_err());
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn hook_command2_respects_section() {
        let previous = TOGGLE_AUTOSTART_COMMAND.swap(54321, Ordering::AcqRel);
        let mut midi_section = KbdSectionInfo { unique_id: 32060 };
        let mut main_section = KbdSectionInfo { unique_id: 0 };

        assert!(!hook_command2(
            &mut midi_section,
            54321,
            0,
            0,
            0,
            std::ptr::null_mut(),
        ));
        assert!(hook_command2(
            &mut main_section,
            54321,
            0,
            0,
            0,
            std::ptr::null_mut(),
        ));
        assert!(hook_command2(
            std::ptr::null_mut(),
            54321,
            0,
            0,
            0,
            std::ptr::null_mut(),
        ));
        assert!(!hook_command2(
            &mut main_section,
            0,
            0,
            0,
            0,
            std::ptr::null_mut(),
        ));

        TOGGLE_AUTOSTART_COMMAND.store(previous, Ordering::Release);
    }
}
