-- Confirm and reclaim a completed Rust worker with the production store APIs.
local root = assert(os.getenv("MCP_REAPER_ROOT"))
local spool = assert(os.getenv("MCP_REAPER_TEST_SPOOL"))
local owner = {
    instance_id = assert(os.getenv("MCP_REAPER_TEST_INSTANCE")),
    session_id = assert(os.getenv("MCP_REAPER_TEST_SESSION")),
    project_id = assert(os.getenv("MCP_REAPER_TEST_PROJECT")),
    job_id = assert(os.getenv("MCP_REAPER_TEST_JOB")),
}
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
_G.reaper = fake.new()
local load_store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))
local store = load_store(H.json, H.check, spool, owner.instance_id, owner.session_id, true)
local path = store.worker_directory(owner.job_id)

-- Surface native metadata failures that production deliberately reports as a
-- boolean. The diagnostic is outside the worker directory being inventoried.
local diagnostic = spool .. "\\cleanup-test-error.txt"
local win = store.windows
local run = win.run
win.run = function(script)
    return run("try {\n" .. script .. "\n} catch { [IO.File]::WriteAllText("
        .. win.literal(diagnostic) .. ", ($_ | Out-String)); throw }")
end
local function checked(result, reason)
    if not result then
        local file = io.open(diagnostic, "rb")
        if file then
            reason = reason .. "\n" .. file:read("*a")
            file:close()
        end
    end
    H.check(result, reason)
end

checked(store.publish_bytes(path .. "\\worker.exit", "0\n", 16, true),
    "could not publish the supervisor's exit evidence")
checked(store.worker_exit_confirmed(owner.job_id, owner),
    "the Lua store rejected the Rust worker's exit or lock")
local removed, reason = store.remove_worker_directory(owner.job_id, owner)
checked(removed, reason or "the Lua store rejected Rust worker output metadata")
