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

mod trace;
#[cfg_attr(not(windows), allow(dead_code))]
mod windows;

use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::path::{Path, PathBuf};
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
fn strip_group_other_write(path: &Path) {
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
fn ensure_executable(path: &Path) -> Result<bool, String> {
    let metadata = std::fs::symlink_metadata(path)
        .map_err(|error| format!("cannot inspect {}: {error}", path.display()))?;
    if !metadata.file_type().is_file() {
        return Err(format!("{} is not a regular file", path.display()));
    }
    Ok(false)
}

fn needs_first_install_prepare(directory: &Path) -> bool {
    let bin = directory.join("bin");
    #[cfg(windows)]
    {
        std::fs::symlink_metadata(bin.join(STAGED_EXECUTABLE)).is_ok()
    }
    #[cfg(not(windows))]
    {
        let executable = bin.join(EXECUTABLE);
        let Ok(metadata) = std::fs::symlink_metadata(&executable) else {
            return true;
        };
        if !metadata.file_type().is_file() {
            return true;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = metadata.permissions().mode() & 0o777;
            let wanted = (mode & !0o022) | 0o100 | ((mode & 0o044) >> 2);
            return wanted != mode;
        }
        #[cfg(not(unix))]
        {
            false
        }
    }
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
    #[cfg(unix)]
    {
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
    let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        trace::record("startup_timer_enter", None);
        if STARTED.swap(true, Ordering::AcqRel) {
            trace::flush();
            return;
        }
        if let Some(register) = api!(REGISTER, RegisterFn) {
            if TIMER_REGISTERED.swap(false, Ordering::AcqRel) {
                // SAFETY: unregisters the same callback registered below.
                unsafe { register(c"-timer".as_ptr(), startup_timer as *mut c_void) };
            }
        }
        let auto = autostart_enabled();
        let should_prepare = auto
            || install_directory()
                .as_deref()
                .is_some_and(needs_first_install_prepare);
        let prepared = if should_prepare {
            trace::record("prepare_start", None);
            let ok = prepare_executable();
            trace::record("prepare_done", Some(if ok { "ok" } else { "failed" }));
            ok
        } else {
            trace::record("prepare_skipped", Some("autostart=off"));
            false
        };
        if prepared && auto {
            trace::record("start_bridge_start", None);
            start_bridge();
            trace::record("start_bridge_done", None);
        }
        trace::record("startup_timer_exit", None);
        trace::flush();
    }));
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
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| dispatch_command(command)))
        .unwrap_or(false)
}

extern "C" fn hook_command2(
    sec: *mut KbdSectionInfo,
    command: c_int,
    _val: c_int,
    _val2: c_int,
    _relmode: c_int,
    _hwnd: *mut c_void,
) -> bool {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        // Actions are registered in the Main section (`unique_id == 0`).
        // SAFETY: when non-null, REAPER passes a valid `KbdSectionInfo` whose first field is `unique_id`.
        if !sec.is_null() && unsafe { (*sec).unique_id } != 0 {
            return false;
        }
        dispatch_command(command)
    }))
    .unwrap_or(false)
}

extern "C" fn toggle_state(command: c_int) -> c_int {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        if command > 0 && command == TOGGLE_AUTOSTART_COMMAND.load(Ordering::Relaxed) {
            autostart_enabled() as c_int
        } else {
            -1
        }
    }))
    .unwrap_or(-1)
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

fn write_c_out(buf: *mut c_char, buf_sz: c_int, text: &str) {
    if buf.is_null() || buf_sz <= 0 {
        return;
    }
    let cap = (buf_sz as usize).saturating_sub(1);
    let mut end = text.len().min(cap);
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    // SAFETY: `buf` is valid for at least `buf_sz` writable bytes.
    unsafe {
        if end > 0 {
            std::ptr::copy_nonoverlapping(text.as_ptr(), buf.cast::<u8>(), end);
        }
        *buf.add(end) = 0;
    }
}

#[cfg(windows)]
fn read_c_in<'a>(ptr: *const c_char) -> Option<&'a str> {
    if ptr.is_null() {
        return None;
    }
    // SAFETY: caller provides a NUL-terminated C string pointer.
    unsafe { CStr::from_ptr(ptr) }.to_str().ok()
}

/// # Safety
///
/// `arglist` must point to at least `needed` elements when non-null and `numparms >= needed`.
unsafe fn vararg_slice<'a>(
    arglist: *mut *mut c_void,
    numparms: c_int,
    needed: usize,
) -> Option<&'a [*mut c_void]> {
    if arglist.is_null() || numparms < 0 || (numparms as usize) < needed {
        return None;
    }
    // SAFETY: caller guarantees `arglist` has at least `numparms` valid pointers.
    Some(unsafe { std::slice::from_raw_parts(arglist, numparms as usize) })
}

extern "C" fn api_version() -> c_int {
    1
}

extern "C" fn vararg_api_version(_arglist: *mut *mut c_void, _numparms: c_int) -> *mut c_void {
    std::panic::catch_unwind(|| (api_version() as isize) as *mut c_void)
        .unwrap_or(std::ptr::null_mut())
}

extern "C" fn api_extension_info(info_out: *mut c_char, info_out_sz: c_int) -> bool {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let info = format!(
            "v1:{}:{}:version={}:pid={}",
            std::env::consts::OS,
            std::env::consts::ARCH,
            env!("CARGO_PKG_VERSION"),
            std::process::id()
        );
        write_c_out(info_out, info_out_sz, &info);
        true
    }))
    .unwrap_or(false)
}

extern "C" fn vararg_extension_info(arglist: *mut *mut c_void, numparms: c_int) -> *mut c_void {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let Some(args) = (unsafe { vararg_slice(arglist, numparms, 2) }) else {
            return std::ptr::null_mut();
        };
        let ok = api_extension_info(args[0].cast::<c_char>(), args[1] as isize as c_int);
        if ok {
            1usize as *mut c_void
        } else {
            std::ptr::null_mut()
        }
    }))
    .unwrap_or(std::ptr::null_mut())
}

extern "C" fn api_process_identity(
    pid: *const c_char,
    result_out: *mut c_char,
    result_out_sz: c_int,
) -> bool {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        #[cfg(windows)]
        {
            let Some(pid_text) = read_c_in(pid) else {
                write_c_out(result_out, result_out_sz, "error\tinvalid pid pointer");
                return false;
            };
            let (ok, output) = windows::process_identity(pid_text);
            write_c_out(result_out, result_out_sz, &output);
            ok
        }
        #[cfg(not(windows))]
        {
            let _ = pid;
            write_c_out(result_out, result_out_sz, "unsupported");
            false
        }
    }))
    .unwrap_or(false)
}

extern "C" fn vararg_process_identity(arglist: *mut *mut c_void, numparms: c_int) -> *mut c_void {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let Some(args) = (unsafe { vararg_slice(arglist, numparms, 3) }) else {
            return std::ptr::null_mut();
        };
        let ok = api_process_identity(
            args[0].cast::<c_char>(),
            args[1].cast::<c_char>(),
            args[2] as isize as c_int,
        );
        if ok {
            1usize as *mut c_void
        } else {
            std::ptr::null_mut()
        }
    }))
    .unwrap_or(std::ptr::null_mut())
}

extern "C" fn api_ensure_private_dir(
    path: *const c_char,
    spool: *const c_char,
    exclusive: bool,
    err_out: *mut c_char,
    err_out_sz: c_int,
) -> bool {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        #[cfg(windows)]
        {
            let (Some(path_text), Some(spool_text)) = (read_c_in(path), read_c_in(spool)) else {
                write_c_out(err_out, err_out_sz, "invalid path or spool pointer");
                return false;
            };
            match windows::ensure_private_dir(path_text, spool_text, exclusive) {
                Ok(()) => {
                    write_c_out(err_out, err_out_sz, "");
                    true
                }
                Err(message) => {
                    write_c_out(err_out, err_out_sz, &message);
                    false
                }
            }
        }
        #[cfg(not(windows))]
        {
            let _ = (path, spool, exclusive);
            write_c_out(err_out, err_out_sz, "unsupported");
            false
        }
    }))
    .unwrap_or(false)
}

extern "C" fn vararg_ensure_private_dir(arglist: *mut *mut c_void, numparms: c_int) -> *mut c_void {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let Some(args) = (unsafe { vararg_slice(arglist, numparms, 5) }) else {
            return std::ptr::null_mut();
        };
        let ok = api_ensure_private_dir(
            args[0].cast::<c_char>(),
            args[1].cast::<c_char>(),
            !args[2].is_null(),
            args[3].cast::<c_char>(),
            args[4] as isize as c_int,
        );
        if ok {
            1usize as *mut c_void
        } else {
            std::ptr::null_mut()
        }
    }))
    .unwrap_or(std::ptr::null_mut())
}

extern "C" fn api_private_publish(
    temp_path: *const c_char,
    dest_path: *const c_char,
    content: *const c_char,
    err_out: *mut c_char,
    err_out_sz: c_int,
) -> bool {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        #[cfg(windows)]
        {
            let (Some(temp_text), Some(dest_text), Some(content_text)) = (
                read_c_in(temp_path),
                read_c_in(dest_path),
                read_c_in(content),
            ) else {
                write_c_out(err_out, err_out_sz, "invalid publish argument pointer");
                return false;
            };
            match windows::private_publish(temp_text, dest_text, content_text.as_bytes()) {
                Ok(()) => {
                    write_c_out(err_out, err_out_sz, "");
                    true
                }
                Err(message) => {
                    write_c_out(err_out, err_out_sz, &message);
                    false
                }
            }
        }
        #[cfg(not(windows))]
        {
            let _ = (temp_path, dest_path, content);
            write_c_out(err_out, err_out_sz, "unsupported");
            false
        }
    }))
    .unwrap_or(false)
}

extern "C" fn vararg_private_publish(arglist: *mut *mut c_void, numparms: c_int) -> *mut c_void {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let Some(args) = (unsafe { vararg_slice(arglist, numparms, 5) }) else {
            return std::ptr::null_mut();
        };
        let ok = api_private_publish(
            args[0].cast::<c_char>(),
            args[1].cast::<c_char>(),
            args[2].cast::<c_char>(),
            args[3].cast::<c_char>(),
            args[4] as isize as c_int,
        );
        if ok {
            1usize as *mut c_void
        } else {
            std::ptr::null_mut()
        }
    }))
    .unwrap_or(std::ptr::null_mut())
}

extern "C" fn api_launch_hidden(
    application: *const c_char,
    command_line: *const c_char,
    err_out: *mut c_char,
    err_out_sz: c_int,
) -> bool {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        #[cfg(windows)]
        {
            let (Some(app_text), Some(cmd_text)) =
                (read_c_in(application), read_c_in(command_line))
            else {
                write_c_out(err_out, err_out_sz, "invalid launch argument pointer");
                return false;
            };
            match windows::launch_hidden(app_text, cmd_text) {
                Ok(()) => {
                    write_c_out(err_out, err_out_sz, "");
                    true
                }
                Err(message) => {
                    write_c_out(err_out, err_out_sz, &message);
                    false
                }
            }
        }
        #[cfg(not(windows))]
        {
            let _ = (application, command_line);
            write_c_out(err_out, err_out_sz, "unsupported");
            false
        }
    }))
    .unwrap_or(false)
}

extern "C" fn vararg_launch_hidden(arglist: *mut *mut c_void, numparms: c_int) -> *mut c_void {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let Some(args) = (unsafe { vararg_slice(arglist, numparms, 4) }) else {
            return std::ptr::null_mut();
        };
        let ok = api_launch_hidden(
            args[0].cast::<c_char>(),
            args[1].cast::<c_char>(),
            args[2].cast::<c_char>(),
            args[3] as isize as c_int,
        );
        if ok {
            1usize as *mut c_void
        } else {
            std::ptr::null_mut()
        }
    }))
    .unwrap_or(std::ptr::null_mut())
}

extern "C" fn api_scoped_inventory(
    root: *const c_char,
    relative: *const c_char,
    limit: c_int,
    result_out: *mut c_char,
    result_out_sz: c_int,
) -> bool {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        #[cfg(windows)]
        {
            let (Some(root_text), Some(relative_text)) = (read_c_in(root), read_c_in(relative))
            else {
                write_c_out(
                    result_out,
                    result_out_sz,
                    "invalid inventory argument pointer",
                );
                return false;
            };
            match windows::scoped_inventory(root_text, relative_text, limit) {
                Ok(output) => {
                    if output.len() >= (result_out_sz as usize).saturating_sub(1) {
                        write_c_out(result_out, result_out_sz, "buffer_too_small");
                        return false;
                    }
                    write_c_out(result_out, result_out_sz, &output);
                    true
                }
                Err(message) => {
                    write_c_out(result_out, result_out_sz, &message);
                    false
                }
            }
        }
        #[cfg(not(windows))]
        {
            let _ = (root, relative, limit);
            write_c_out(result_out, result_out_sz, "unsupported");
            false
        }
    }))
    .unwrap_or(false)
}

extern "C" fn vararg_scoped_inventory(arglist: *mut *mut c_void, numparms: c_int) -> *mut c_void {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let Some(args) = (unsafe { vararg_slice(arglist, numparms, 5) }) else {
            return std::ptr::null_mut();
        };
        let ok = api_scoped_inventory(
            args[0].cast::<c_char>(),
            args[1].cast::<c_char>(),
            args[2] as isize as c_int,
            args[3].cast::<c_char>(),
            args[4] as isize as c_int,
        );
        if ok {
            1usize as *mut c_void
        } else {
            std::ptr::null_mut()
        }
    }))
    .unwrap_or(std::ptr::null_mut())
}

struct ApiExport {
    reg_func: &'static CStr,
    unreg_func: &'static CStr,
    func: *mut c_void,
    reg_vararg: &'static CStr,
    unreg_vararg: &'static CStr,
    vararg: *mut c_void,
    reg_def: &'static CStr,
    unreg_def: &'static CStr,
    def: &'static [u8],
}

// SAFETY: ApiExport only holds immutable static C strings and static function pointers.
unsafe impl Sync for ApiExport {}

static API_EXPORTS: [ApiExport; 7] = [
    ApiExport {
        reg_func: c"API_MCPReaper_ApiVersion",
        unreg_func: c"-API_MCPReaper_ApiVersion",
        func: api_version as *mut c_void,
        reg_vararg: c"APIvararg_MCPReaper_ApiVersion",
        unreg_vararg: c"-APIvararg_MCPReaper_ApiVersion",
        vararg: vararg_api_version as *mut c_void,
        reg_def: c"APIdef_MCPReaper_ApiVersion",
        unreg_def: c"-APIdef_MCPReaper_ApiVersion",
        def: b"int\0\0\0Returns the mcp-reaper native extension API version.\0",
    },
    ApiExport {
        reg_func: c"API_MCPReaper_ExtensionInfo",
        unreg_func: c"-API_MCPReaper_ExtensionInfo",
        func: api_extension_info as *mut c_void,
        reg_vararg: c"APIvararg_MCPReaper_ExtensionInfo",
        unreg_vararg: c"-APIvararg_MCPReaper_ExtensionInfo",
        vararg: vararg_extension_info as *mut c_void,
        reg_def: c"APIdef_MCPReaper_ExtensionInfo",
        unreg_def: c"-APIdef_MCPReaper_ExtensionInfo",
        def: b"bool\0char*,int\0infoOut,infoOut_sz\0Returns mcp-reaper extension version, OS, arch and host PID.\0",
    },
    ApiExport {
        reg_func: c"API_MCPReaper_ProcessIdentity",
        unreg_func: c"-API_MCPReaper_ProcessIdentity",
        func: api_process_identity as *mut c_void,
        reg_vararg: c"APIvararg_MCPReaper_ProcessIdentity",
        unreg_vararg: c"-APIvararg_MCPReaper_ProcessIdentity",
        vararg: vararg_process_identity as *mut c_void,
        reg_def: c"APIdef_MCPReaper_ProcessIdentity",
        unreg_def: c"-APIdef_MCPReaper_ProcessIdentity",
        def: b"bool\0const char*,char*,int\0pid,resultOut,resultOut_sz\0Queries Windows process creation identity without spawning a shell.\0",
    },
    ApiExport {
        reg_func: c"API_MCPReaper_EnsurePrivateDir",
        unreg_func: c"-API_MCPReaper_EnsurePrivateDir",
        func: api_ensure_private_dir as *mut c_void,
        reg_vararg: c"APIvararg_MCPReaper_EnsurePrivateDir",
        unreg_vararg: c"-APIvararg_MCPReaper_EnsurePrivateDir",
        vararg: vararg_ensure_private_dir as *mut c_void,
        reg_def: c"APIdef_MCPReaper_EnsurePrivateDir",
        unreg_def: c"-APIdef_MCPReaper_EnsurePrivateDir",
        def: b"bool\0const char*,const char*,bool,char*,int\0path,spool,exclusive,errOut,errOut_sz\0Ensures a private Windows spool directory with protected user/SYSTEM ACL.\0",
    },
    ApiExport {
        reg_func: c"API_MCPReaper_PrivatePublish",
        unreg_func: c"-API_MCPReaper_PrivatePublish",
        func: api_private_publish as *mut c_void,
        reg_vararg: c"APIvararg_MCPReaper_PrivatePublish",
        unreg_vararg: c"-APIvararg_MCPReaper_PrivatePublish",
        vararg: vararg_private_publish as *mut c_void,
        reg_def: c"APIdef_MCPReaper_PrivatePublish",
        unreg_def: c"-APIdef_MCPReaper_PrivatePublish",
        def: b"bool\0const char*,const char*,const char*,char*,int\0tempPath,destPath,content,errOut,errOut_sz\0Atomically publishes a private Windows file with protected user/SYSTEM ACL.\0",
    },
    ApiExport {
        reg_func: c"API_MCPReaper_LaunchHidden",
        unreg_func: c"-API_MCPReaper_LaunchHidden",
        func: api_launch_hidden as *mut c_void,
        reg_vararg: c"APIvararg_MCPReaper_LaunchHidden",
        unreg_vararg: c"-APIvararg_MCPReaper_LaunchHidden",
        vararg: vararg_launch_hidden as *mut c_void,
        reg_def: c"APIdef_MCPReaper_LaunchHidden",
        unreg_def: c"-APIdef_MCPReaper_LaunchHidden",
        def: b"bool\0const char*,const char*,char*,int\0application,commandLine,errOut,errOut_sz\0Launches a hidden Windows PowerShell helper without waiting for exit.\0",
    },
    ApiExport {
        reg_func: c"API_MCPReaper_ScopedInventory",
        unreg_func: c"-API_MCPReaper_ScopedInventory",
        func: api_scoped_inventory as *mut c_void,
        reg_vararg: c"APIvararg_MCPReaper_ScopedInventory",
        unreg_vararg: c"-APIvararg_MCPReaper_ScopedInventory",
        vararg: vararg_scoped_inventory as *mut c_void,
        reg_def: c"APIdef_MCPReaper_ScopedInventory",
        unreg_def: c"-APIdef_MCPReaper_ScopedInventory",
        def: b"bool\0const char*,const char*,int,char*,int\0root,relative,limit,resultNeedBig,resultNeedBig_sz\0Lists a private Windows spool subdirectory without spawning PowerShell.\0",
    },
];

fn register_apis(register: RegisterFn) {
    for export in &API_EXPORTS {
        // SAFETY: static C keys, function pointers, and 4-part NUL-separated APIdef strings.
        unsafe {
            register(export.reg_func.as_ptr(), export.func);
            register(export.reg_vararg.as_ptr(), export.vararg);
            register(
                export.reg_def.as_ptr(),
                export.def.as_ptr().cast_mut().cast(),
            );
        }
    }
}

fn unregister_apis(register: RegisterFn) {
    for export in &API_EXPORTS {
        // SAFETY: unregister matching API keys on extension unload.
        unsafe {
            register(export.unreg_func.as_ptr(), export.func);
            register(export.unreg_vararg.as_ptr(), export.vararg);
            register(
                export.unreg_def.as_ptr(),
                export.def.as_ptr().cast_mut().cast(),
            );
        }
    }
}

/// # Safety
///
/// Called by REAPER with its plug-in info record on load and with null on unload.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn ReaperPluginEntry(
    _instance: *mut c_void,
    info: *mut ReaperPluginInfo,
) -> c_int {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        if info.is_null() {
            if let Some(register) = api!(REGISTER, RegisterFn) {
                if TIMER_REGISTERED.swap(false, Ordering::AcqRel) {
                    // SAFETY: unregisters the callback registered on load.
                    unsafe { register(c"-timer".as_ptr(), startup_timer as *mut c_void) };
                }
                unregister_apis(register);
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
        trace::init_from_env();
        trace::record("plugin_entry", None);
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
        register_apis(register);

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
        trace::record("plugin_registered", None);
        1
    }))
    .unwrap_or(0)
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

    #[test]
    fn api_export_definitions_have_four_nul_terminated_fields_and_matching_arities() {
        for export in &super::API_EXPORTS {
            assert_eq!(export.def.last().copied(), Some(0));
            let fields: Vec<&[u8]> = export.def[..export.def.len() - 1]
                .split(|b| *b == 0)
                .collect();
            assert_eq!(fields.len(), 4, "expected 4 fields in {:?}", export.reg_def);
            let ret = std::str::from_utf8(fields[0]).unwrap();
            let types = std::str::from_utf8(fields[1]).unwrap();
            let names = std::str::from_utf8(fields[2]).unwrap();
            let help = std::str::from_utf8(fields[3]).unwrap();
            assert!(!ret.is_empty());
            assert!(!help.is_empty());
            let type_list: Vec<&str> = if types.is_empty() {
                vec![]
            } else {
                types.split(',').collect()
            };
            let name_list: Vec<&str> = if names.is_empty() {
                vec![]
            } else {
                names.split(',').collect()
            };
            assert_eq!(
                type_list.len(),
                name_list.len(),
                "arity mismatch in {:?}",
                export.reg_def
            );
        }
    }

    #[test]
    fn vararg_wrappers_marshal_strings_booleans_and_buffers_safely() {
        assert_eq!(
            super::vararg_api_version(std::ptr::null_mut(), 0) as isize,
            1
        );

        let mut buf = [0 as std::ffi::c_char; 128];
        let mut args = [buf.as_mut_ptr().cast(), buf.len() as *mut std::ffi::c_void];
        let ok = super::vararg_extension_info(args.as_mut_ptr(), args.len() as std::ffi::c_int);
        assert_eq!(ok as usize, 1);
        let text = unsafe { std::ffi::CStr::from_ptr(buf.as_ptr()) }
            .to_str()
            .unwrap();
        assert!(text.starts_with("v1:"), "{text}");
        assert!(text.contains("pid="), "{text}");

        // Too few arguments fail closed without panicking or writing.
        assert!(super::vararg_extension_info(args.as_mut_ptr(), 1).is_null());

        // Truncates cleanly at a UTF-8 character boundary.
        let mut small = [0 as std::ffi::c_char; 5];
        super::write_c_out(small.as_mut_ptr(), 5, "abcé");
        let small_text = unsafe { std::ffi::CStr::from_ptr(small.as_ptr()) }
            .to_str()
            .unwrap();
        assert_eq!(small_text, "abc");

        // ProcessIdentity vararg behaves consistently with platform.
        let mut id_buf = [0 as std::ffi::c_char; 256];
        let self_arg = c"self";
        let mut id_args = [
            self_arg.as_ptr().cast_mut().cast(),
            id_buf.as_mut_ptr().cast(),
            id_buf.len() as *mut std::ffi::c_void,
        ];
        let id_ret =
            super::vararg_process_identity(id_args.as_mut_ptr(), id_args.len() as std::ffi::c_int);
        let id_text = unsafe { std::ffi::CStr::from_ptr(id_buf.as_ptr()) }
            .to_str()
            .unwrap();
        #[cfg(windows)]
        {
            assert_eq!(id_ret as usize, 1);
            assert!(id_text.starts_with("alive\t"), "{id_text}");
        }
        #[cfg(not(windows))]
        {
            assert!(id_ret.is_null());
            assert_eq!(id_text, "unsupported");
        }

        // ScopedInventory vararg validates buffer sizing and platform behavior.
        assert!(super::vararg_scoped_inventory(id_args.as_mut_ptr(), 4).is_null());
        let mut inv_buf = [0 as std::ffi::c_char; 64];
        let root_arg = c"C:\\nonexistent\\spool";
        let rel_arg = c"instances";
        let mut inv_args = [
            root_arg.as_ptr().cast_mut().cast(),
            rel_arg.as_ptr().cast_mut().cast(),
            16isize as *mut std::ffi::c_void,
            inv_buf.as_mut_ptr().cast(),
            inv_buf.len() as *mut std::ffi::c_void,
        ];
        let inv_ret = super::vararg_scoped_inventory(
            inv_args.as_mut_ptr(),
            inv_args.len() as std::ffi::c_int,
        );
        let inv_text = unsafe { std::ffi::CStr::from_ptr(inv_buf.as_ptr()) }
            .to_str()
            .unwrap();
        assert!(inv_ret.is_null());
        #[cfg(not(windows))]
        assert_eq!(inv_text, "unsupported");
        #[cfg(windows)]
        assert!(!inv_text.is_empty());
    }

    #[test]
    fn needs_first_install_prepare_tracks_materialization_state() {
        let dir = std::env::temp_dir().join(format!(
            "reaper_mcp_reaper_prepare_test_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("clock")
                .as_nanos()
        ));
        let bin = dir.join("bin");
        std::fs::create_dir_all(&bin).expect("create bin dir");

        #[cfg(windows)]
        {
            assert!(!super::needs_first_install_prepare(&dir));
            std::fs::write(bin.join(super::STAGED_EXECUTABLE), b"staged").unwrap();
            assert!(super::needs_first_install_prepare(&dir));
        }

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let exe = bin.join(super::EXECUTABLE);
            assert!(super::needs_first_install_prepare(&dir));
            std::fs::write(&exe, b"bin").unwrap();
            std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o664)).unwrap();
            assert!(super::needs_first_install_prepare(&dir));
            std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o775)).unwrap();
            assert!(super::needs_first_install_prepare(&dir));
            std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755)).unwrap();
            assert!(!super::needs_first_install_prepare(&dir));
        }

        let _ = std::fs::remove_dir_all(&dir);
    }
}
