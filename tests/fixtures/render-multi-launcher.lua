local root, workspace, platform, manifest, publish_manifest, stage, target = ...
local sep = platform == "windows" and "\\" or "/"
-- Generate the Windows launcher even on Unix.
package.config = sep
local token = "mcp-render-" .. ("a"):rep(32)
local instance, session, project = ("1"):rep(32), ("2"):rep(32), ("3"):rep(32)
local id = instance .. "-" .. ("4"):rep(32)
local function write(name, content)
    local file = assert(io.open(name, "wb"))
    assert(file:write(content))
    assert(file:close())
end
local json = assert(loadfile(root .. "/bridge/mcp_reaper_json.lua"))()
local common = {}
local tools = assert(loadfile(root .. "/bridge/mcp_reaper_render.lua"))(
    json, assert, common, {absolute_path = function(value) return value end},
    {directory = workspace .. "/spool"})
local base = workspace .. "/spool/" .. token
local owner = {
    version = 2, token = token, instance_id = instance, session_id = session,
    project_id = project, job_id = id,
}
write(base .. (platform == "windows" and ".ps1" or ".sh"),
    common.render_worker_script(workspace .. "/reaper", workspace .. "/reaper.ini",
        workspace .. "/resources", base .. ".profile", workspace .. "/project/." .. token .. ".rpp",
        stage, target, base .. ".done", base .. ".cancel", base .. ".log", base .. ".lock",
        os.time() + 20, owner, manifest, publish_manifest))
print("ready")
io.stdout:flush()
