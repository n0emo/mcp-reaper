-- Offline Windows production spool/cleanup contract. Does not launch REAPER.
local root = assert(os.getenv("MCP_REAPER_ROOT"))
local spool = assert(os.getenv("MCP_REAPER_TEST_SPOOL"))
if package.config:sub(1, 1) ~= "\\" then return end
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local fake_state
_G.reaper, fake_state = fake.new()
local load_store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))
local instance, session = ("1"):rep(32), ("2"):rep(32)
local store = load_store(H.json, H.check, spool, instance, session)
local win = store.windows
local function close_file(path)
    local file = io.open(path, "rb")
    if file then file:close(); return true end
end
reaper.file_exists = close_file
local function powershell(body)
    H.check(win.run(body), "Windows fixture setup failed")
end

H.check(store.heartbeat(false), "fresh private spool could not publish its heartbeat")
powershell(win.files .. "\n$f=New-Object McpWindowsFiles; try {"
    .. "$null=$f.Directory(" .. win.literal(store.directory .. "\\jobs") .. ",$true,$false);"
    .. "$stream=$f.ReadFile(" .. win.literal(store.instances_directory .. "\\" .. instance .. ".json")
    .. "," .. win.literal(spool) .. ",2,$false); $stream.Dispose() } finally { $f.Dispose() }")

local shared = spool .. "\\shared"
local shared_acl = spool .. "\\shared.acl"
powershell("$p=" .. win.literal(shared) .. "; [IO.Directory]::CreateDirectory($p) | Out-Null;"
    .. "$acl=[IO.Directory]::GetAccessControl($p);"
    .. "$sid=New-Object Security.Principal.SecurityIdentifier('S-1-5-32-545');"
    .. "$acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid,'ReadAndExecute','Allow')));"
    .. "[IO.Directory]::SetAccessControl($p,$acl);"
    .. "[IO.File]::WriteAllText(" .. win.literal(shared_acl) .. ",[IO.Directory]::GetAccessControl($p).Sddl)")
H.check(not pcall(load_store, H.json, H.check, shared, instance, session),
    "an existing shared spool was accepted")
powershell("if ([IO.Directory]::GetAccessControl(" .. win.literal(shared) .. ").Sddl -cne [IO.File]::ReadAllText("
    .. win.literal(shared_acl) .. ")) {throw 'The shared ACL was changed'}")

local record = store.directory .. "\\interrupted.json"
H.check(store.publish_bytes(record .. ".previous", '{"interrupted":true}', 128, true),
    "could not create previous-file recovery evidence")
H.check(store.read_record(record).interrupted == true, "an absent primary did not recover its previous file")
H.check(store.publish_bytes(record, "{", 128, true), "could not create a malformed primary")
H.check(store.read_record(record) == nil, "a malformed primary resurrected previous-file evidence")

local outside = spool .. "\\sentinel"
H.check(store.publish_bytes(outside, "outside", 128, true), "could not seed the outside sentinel")
for index = 1, 3 do
    local job = instance .. "-" .. ("%032x"):format(index)
    local owner = {instance_id=instance, session_id=session, project_id=("3"):rep(32), job_id=job}
    local path = store.worker_directory(job)
    H.check(store.exclusive_directory(path), "could not create the private worker directory")
    H.check(not store.exclusive_directory(path), "exclusive creation reused an existing worker directory")
    H.check(store.publish_control(path, "request.json", {protocol=1,event="capture",owner=owner}),
        "could not publish the owned request")
    H.check(store.publish_bytes(path .. "\\worker.exit", "0\n", 16, true), "could not publish the exit")
    local lock = path .. "\\.worker.lock"
    if index == 1 then
        powershell("New-Item -ItemType HardLink -Path " .. win.literal(lock)
            .. " -Target " .. win.literal(outside) .. " | Out-Null")
        H.check(not store.worker_exit_confirmed(job, owner) and not store.remove_worker_directory(job, owner)
            and close_file(path .. "\\request.json"), "a replaced worker lock authorized cleanup")
        H.check(os.remove(lock) and close_file(outside), "cleanup changed the outside sentinel")
    end
    H.check(store.publish_bytes(lock, "", 16, true), "could not create the test lock")
    if index == 1 then
        local release = spool .. "\\release-lock"
        local script = "$ErrorActionPreference='Stop'\n" .. win.files
            .. "\n$f=New-Object McpWindowsFiles; $lock=$f.ExclusiveLock("
            .. win.literal(path) .. ",'.worker.lock'); try {"
            .. "[Console]::WriteLine('held'); $watch=[Diagnostics.Stopwatch]::StartNew();"
            .. "while (![IO.File]::Exists(" .. win.literal(release)
            .. ") -and $watch.Elapsed.TotalSeconds -lt 12) { Start-Sleep -Milliseconds 25 }"
            .. "} finally { $lock.Dispose(); $f.Dispose() }"
        local script_path = spool .. "\\test-holder.ps1"
        H.check(store.publish_bytes(script_path, script, 64 * 1024, true), "could not publish the test lock holder")
        local holder = assert(io.popen(win.command(script_path, script), "r"))
        H.check(holder:read("*l") == "held", "could not hold the exact Windows worker lock")
        H.check(not store.worker_exit_confirmed(job, owner) and not store.remove_worker_directory(job, owner)
            and close_file(path .. "\\request.json"), "cleanup modified a held worker directory")
        local released = assert(io.open(release, "wb"))
        assert(released:write("release"))
        assert(released:close())
        H.check(holder:close(), "Windows worker lock holder did not exit")
    end
    H.check(store.worker_exit_confirmed(job, owner), "a matching free lock blocked exit confirmation")
    H.check(store.remove_worker_directory(job, owner) and not close_file(path .. "\\request.json"),
        "a confirmed worker directory was not reclaimed")
end
-- Owner fields must be JSON strings. Truthy booleans/numbers/arrays are not
-- interchangeable with the independently supplied owner.
local malformed_job = instance .. "-" .. ("9"):rep(32)
local malformed_owner = {instance_id=true, session_id=session, project_id=("3"):rep(32), job_id=malformed_job}
local valid_owner = {instance_id=instance, session_id=session, project_id=("3"):rep(32), job_id=malformed_job}
local malformed_path = store.worker_directory(malformed_job)
H.check(store.exclusive_directory(malformed_path), "could not create malformed-owner fixture")
H.check(store.publish_control(malformed_path, "request.json",
    {protocol=1,event="capture",owner=malformed_owner}), "could not seed malformed owner")
H.check(store.publish_bytes(malformed_path .. "\\worker.exit", "0\n", 16, true), "could not seed malformed exit")
H.check(store.publish_bytes(malformed_path .. "\\.worker.lock", "", 16, true), "could not seed malformed lock")
H.check(not store.worker_exit_confirmed(malformed_job, valid_owner) and not store.remove_worker_directory(malformed_job, valid_owner)
    and close_file(malformed_path .. "\\request.json"), "a malformed owner authorized worker cleanup")
local valid_request = H.json.encode({protocol=1,event="capture",owner=valid_owner})
H.check(store.publish_bytes(malformed_path .. "\\request.json", valid_request, 16384, true),
    "could not replace the malformed request")
local malformed_marker = H.json.encode({protocol=1,event="cleanup_confirmed",
    owner={instance_id=("1"):rep(32),session_id=true,project_id=("3"):rep(32),job_id=malformed_job}})
H.check(store.publish_bytes(malformed_path .. "\\worker-cleanup.json", malformed_marker, 16384, true),
    "could not seed malformed cleanup marker")
H.check(not store.worker_exit_confirmed(malformed_job, valid_owner) and not store.remove_worker_directory(malformed_job, valid_owner),
    "a malformed cleanup marker authorized worker cleanup")
H.check(os.remove(malformed_path .. "\\worker-cleanup.json"), "could not remove malformed cleanup marker")
H.check(store.remove_worker_directory(malformed_job, valid_owner), "a valid worker was not reclaimed after malformed evidence")

-- A read-only chain pin blocks renaming a pinned ancestor; after release the
-- same rename succeeds.
local pin_target = spool .. "\\pin-target"
H.check(store.exclusive_directory(pin_target), "could not create the pin target")
local pin_release = spool .. "\\release-pin"
local pin_script = "$ErrorActionPreference='Stop'\n" .. win.files
    .. "\n$f=New-Object McpWindowsFiles; $pin=$f.Pin(" .. win.literal(pin_target) .. ",$false,$false,$false);"
    .. " try {[Console]::WriteLine('held');$watch=[Diagnostics.Stopwatch]::StartNew();"
    .. "while (![IO.File]::Exists(" .. win.literal(pin_release) .. ") -and $watch.Elapsed.TotalSeconds -lt 12)"
    .. "{Start-Sleep -Milliseconds 25}} finally {$pin.Dispose();$f.Dispose()}"
local pin_script_path = spool .. "\\pin-holder.ps1"
H.check(store.publish_bytes(pin_script_path, pin_script, 64 * 1024, true), "could not publish pin holder")
local pin_holder = assert(io.popen(win.command(pin_script_path, pin_script), "r"))
H.check(pin_holder:read("*l") == "held", "could not hold the production directory pin")
H.check(not os.rename(pin_target, pin_target .. "-moved"), "a held production pin allowed an ancestor rename")
local pin_released = assert(io.open(pin_release, "wb")); assert(pin_released:write("release")); assert(pin_released:close())
H.check(pin_holder:close(), "pin holder did not exit")
H.check(os.rename(pin_target, pin_target .. "-moved"), "released production pin still blocked rename")
H.check(win.run("[IO.Directory]::Delete(" .. win.literal(pin_target .. "-moved") .. ")"),
    "could not remove the renamed pin target")

-- A non-inheritable, current-user/SYSTEM-only existing directory is accepted
-- unchanged; new files still carry their own strict protected DACL.
local second_spool = spool .. "\\second"
local second_instances = second_spool .. "\\instances"
H.check(win.run(win.files .. "\n$f=New-Object McpWindowsFiles;"
    .. "$null=$f.EnsurePrivateDirectory(" .. win.literal(second_spool) .. "," .. win.literal(second_spool) .. ",$false);"
    .. "$f.Dispose()"), "could not create the second spool")
powershell("$p=" .. win.literal(second_instances) .. "; [IO.Directory]::CreateDirectory($p)|Out-Null;"
    .. "$acl=New-Object Security.AccessControl.DirectorySecurity;"
    .. "$acl.SetAccessRuleProtection($true,$false);"
    .. "$user=[Security.Principal.WindowsIdentity]::GetCurrent().User;$acl.SetOwner($user);"
    .. "foreach($sid in @($user,(New-Object Security.Principal.SecurityIdentifier('S-1-5-18'))))"
    .. "{$acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid,'FullControl','None','None','Allow')))};"
    .. "[IO.Directory]::SetAccessControl($p,$acl)")
local second = assert(load_store(H.json, H.check, second_spool, instance, session, false))
H.check(second.heartbeat(false), "a non-inheritable private directory could not publish its heartbeat")
local heartbeat_path = second.instances_directory .. "\\" .. instance .. ".json"
local acl_pipe = win.capture("[Console]::Write(([IO.File]::GetAccessControl("
    .. win.literal(heartbeat_path) .. ")).Sddl)")
local acl = acl_pipe:read("*a") or ""
H.check(acl_pipe:close(), "could not read the heartbeat DACL")
H.check(not acl:find(";BA)") and not acl:find(";AU)") and not acl:find("AI"),
    "the heartbeat inherited access: " .. acl)
H.check(select(2, acl:gsub("%(A;", "")) == 2, "the heartbeat DACL is not exactly user and SYSTEM: " .. acl)

-- Metadata identity includes link count and file ID. A hardlink is not a
-- replayable private journal, and a same-size replacement does not reuse the
-- old cached identity.
local metadata = spool .. "\\metadata"
H.check(store.exclusive_directory(metadata), "could not create the metadata fixture")
local journal = metadata .. "\\journal.json"
H.check(store.publish_bytes(journal, "AAAA", 128, true), "could not create the journal fixture")
powershell("New-Item -ItemType HardLink -Path " .. win.literal(metadata .. "\\linked.json")
    .. " -Target " .. win.literal(journal) .. " | Out-Null")
local state, entries = store.scoped_inventory(metadata, 16)
H.check(state == "readable" and entries["journal.json"].kind == "unsafe"
    and entries["linked.json"].kind == "unsafe", "hardlinked journal files were treated as replay evidence")
local normal = metadata .. "\\cached.json"
H.check(store.publish_bytes(normal, '{"a":"1"}', 128, true), "could not create the cached journal")
local _, cached_entries = store.scoped_inventory(metadata, 16)
local cached = cached_entries["cached.json"]
H.check(cached and cached.kind == "file" and store.read_private_record(normal, 128, cached),
    "a normal journal did not verify")
powershell("$p=" .. win.literal(normal) .. ";$t=[IO.File]::GetLastWriteTimeUtc($p);"
    .. "$c=[IO.File]::GetCreationTimeUtc($p);"
    .. "[IO.File]::WriteAllText($p,'{\"a\":\"2\"}');[IO.File]::SetLastWriteTimeUtc($p,$t);"
    .. "[IO.File]::SetCreationTimeUtc($p,$c)")
H.check(store.read_private_record(normal, 128, cached) == nil,
    "a replaced same-size journal reused its cached identity")
H.check(os.remove(metadata .. "\\linked.json") and os.remove(journal) and os.remove(normal),
    "could not remove metadata fixtures")

-- Settled helper residue can be reclaimed; an unrelated entry pins staging.
store.private_directory(store.artifacts_directory)
local residue_id = "art1_" .. ("8"):rep(32)
local residue_dir = store.artifact_directory(residue_id)
H.check(store.exclusive_directory(residue_dir), "could not create residue staging")
local residue_owner = {instance_id=instance, session_id=session, project_id=("3"):rep(32), job_id=("7"):rep(32) .. "-" .. ("6"):rep(32)}
H.check(store.publish_bytes(residue_dir .. "\\reservation.json", H.json.encode({version=1,
    artifact_id=residue_id, owner=residue_owner}), 16384, true), "could not seed residue reservation")
H.check(store.publish_bytes(residue_dir .. "\\payload.part", "partial", 128, true), "could not seed residue payload")
H.check(store.publish_bytes(residue_dir .. "\\.render-copy.ps1", "residue", 128, true), "could not seed helper residue")
H.check(store.remove_artifact_staging(residue_id, residue_owner), "settled helper residue was not reclaimed")
local foreign_id = "art1_" .. ("5"):rep(32)
local foreign_dir = store.artifact_directory(foreign_id)
H.check(store.exclusive_directory(foreign_dir), "could not create foreign staging")
H.check(store.publish_bytes(foreign_dir .. "\\reservation.json", H.json.encode({version=1,
    artifact_id=foreign_id, owner=residue_owner}), 16384, true), "could not seed foreign reservation")
H.check(store.publish_bytes(foreign_dir .. "\\foreign.bin", "foreign", 128, true), "could not seed foreign entry")
H.check(not store.remove_artifact_staging(foreign_id, residue_owner)
    and close_file(foreign_dir .. "\\foreign.bin"), "an unrelated staging entry was deleted")
-- A hardlinked journal is rejected by the actual edit-request consumer before
-- dispatch or retention pruning, not only by the metadata helper.
local edit_project = fake_state.add_project("Windows edit", "C:\\edit.rpp")
edit_project.id = ("4"):rep(32)
local edit_common = H.common()
local edit_dispatch = 0
local edit = assert(loadfile(H.bridge .. "mcp_reaper_edit_requests.lua"))(H.json, H.check,
    edit_common, {
        store=store, instance_id=instance, session_id=session, check_target=function() end,
        target_project=function() return edit_project end,
        selected=function(project, callback) return callback(project.pointer) end,
        diagnostic=tostring, project_if_open=function() return true end,
    })
local function edit_args(id)
    return {request_id=id, expected_revision=edit_common.project_revision(edit_project.pointer),
        steps=H.json.array({{tool="execute_lua", namespace="execution_json", arguments={source="return true"}}})}
end
local function edit_target()
    return {instance_id=instance, project_id=edit_project.id}
end
local function edit_dispatch_fn()
    edit_dispatch = edit_dispatch + 1
    return {status="ok"}
end
local first_edit = edit.apply_edit_request(edit_args("windows-edit"), edit_target(), edit_dispatch_fn)
H.check(first_edit and first_edit.state == "completed" and edit_dispatch == 1,
    "Windows edit journal setup failed: " .. H.json.encode(first_edit or {}))
local edit_dir = store.directory .. "\\edit-requests"
local started = edit_dir .. "\\edit-windows-edit.started.json"
local linked = edit_dir .. "\\edit-windows-edit.started-linked.json"
powershell("New-Item -ItemType HardLink -Path " .. win.literal(linked)
    .. " -Target " .. win.literal(started) .. " | Out-Null")
local accepted, failure = pcall(edit.apply_edit_request, edit_args("windows-hardlink"), edit_target(),
    edit_dispatch_fn)
H.check(not accepted and edit_dispatch == 1, "a hardlinked edit journal was dispatched: " .. tostring(failure))
H.check(close_file(started) and close_file(linked), "edit consumer pruned hardlinked replay evidence")
H.check(os.remove(linked), "could not remove the edit hardlink")
H.check(edit.apply_edit_request(edit_args("windows-hardlink"), edit_target(), edit_dispatch_fn).state == "completed"
    and edit_dispatch == 2, "edit journal did not recover after the hardlink was removed")
print("Windows private spool and worker cleanup contract passed")
