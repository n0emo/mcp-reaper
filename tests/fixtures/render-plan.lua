local root, directory, pattern, targets_file, output = ...
local function read_lines(path)
    local values = {}
    for line in io.lines(path) do values[#values + 1] = line end
    return values
end
local targets = read_lines(targets_file)
local json = assert(loadfile(root .. "/bridge/mcp_reaper_json.lua"))()
local common = {
    utf8_string = tostring,
    integer = function(value, minimum, maximum)
        return type(value) == "number" and value >= minimum and value <= maximum and value % 1 == 0
    end,
    check_revision = function() end,
    project_revision = function() return "fixture-revision" end,
}
reaper = {
    GetSetProjectInfo = function() return 0 end,
    GetSetProjectInfo_String = function(_, key)
        return true, ({
            RENDER_FILE = directory,
            RENDER_PATTERN = pattern,
            RENDER_TARGETS = table.concat(targets, ";"),
        })[key] or ""
    end,
    file_exists = function(path)
        local handle = io.open(path, "rb")
        if not handle then return false end
        handle:close()
        return true
    end,
}
local module = assert(loadfile(root .. "/bridge/mcp_reaper_render.lua"))(
    json, assert, common, {
        absolute_path = function(value) return value end,
        result = function(_, value) return value end,
    },
    {directory = directory .. "/spool"})
local plan = common.render_plan(0)
local settings = module.get_render_settings(0, {expected_revision = "fixture-revision"})
local file = assert(io.open(output, "wb"))
for index, row in ipairs(plan) do
    assert(file:write(row.target .. "\t" .. row.relative .. "\n"))
end
assert(file:close())
print(#plan .. "\t" .. #settings.targets .. "\t" .. tostring(settings.target_count) .. "\t"
    .. tostring(settings.targets_truncated))
