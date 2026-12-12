local directory, transaction, binding = ...
directory = directory .. "/"
local store = assert(io.open(directory .. "mcp_reaper_runtime_store.lua", "rb"))
local version = assert(store:read("*a"):match('store%.bridge_version%s*=%s*"([^"]+)"'))
store:close()
local json = dofile(directory .. "mcp_reaper_json.lua")
local launch = assert(loadfile(directory .. "mcp_reaper_render_publisher.lua"))
local function quote(path) return "'" .. path:gsub("'", "'\\''") .. "'" end
io.write(launch(directory, transaction, binding, version, json, quote))
