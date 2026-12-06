-- Shared harness for the offline provider/resource/action conformance suite.
-- These fixtures are synthetic. A pass here is not native provider evidence.

local harness = {}

local source = debug.getinfo(1, "S").source
local fixture_directory = source:match("^@(.*[/\\])") or "./"
local root = os.getenv("MCP_REAPER_ROOT")
if not root or root == "" then
    root = fixture_directory:gsub("[/\\]tests[/\\]fixtures[/\\]provider%-contracts[/\\]?$", "")
end

harness.root = root
harness.fixture_directory = fixture_directory
harness.bridge_directory = root .. "/bridge/"
harness.bridge = harness.bridge_directory
harness.fixture = fixture_directory

local json = assert(loadfile(harness.bridge_directory .. "mcp_reaper_json.lua"))()
harness.json = json

local passed, failed = 0, {}

function harness.check(condition, message)
    if not condition then error(message, 2) end
end

function harness.case(name, operation)
    local ok, problem = xpcall(operation, function(error)
        return tostring(error):gsub("%s+$", "")
    end)
    if ok then
        passed = passed + 1
        print("PASS\t" .. name)
    else
        local message = tostring(problem):gsub("[\r\n]+", "\\n")
        failed[#failed + 1] = name .. "\t" .. message
        print("FAIL\t" .. name .. "\t" .. message)
    end
end

function harness.finish(label)
    print(string.format("SUMMARY\t%s\t%d passed\t%d failed", label, passed, #failed))
    if #failed > 0 then
        for _, failure in ipairs(failed) do
            print("DETAIL\t" .. failure)
        end
        os.exit(1)
    end
end

function harness.expect_error(operation, pattern, label)
    local ok, problem = pcall(operation)
    harness.check(not ok, (label or "operation") .. " unexpectedly succeeded")
    local message = tostring(problem)
    if pattern then
        harness.check(message:find(pattern, 1, true) ~= nil,
            (label or "operation") .. " error did not contain `" .. pattern .. "`: " .. message)
    end
    return message
end

function harness.userdata()
    return assert(io.tmpfile())
end

function harness.guid(seed)
    local number = tonumber(seed) or 1
    return string.format("{%08X-0000-0000-0000-%012X}", number, number)
end

function harness.guid_pattern()
    return "^{" .. ("%x"):rep(8) .. ("%-" .. ("%x"):rep(4)):rep(3)
        .. "%-" .. ("%x"):rep(12) .. "}$"
end

function harness.common()
    local check = function(condition, message)
        if not condition then error(message, 0) end
    end
    local json_module = harness.json
    return assert(loadfile(harness.bridge_directory .. "mcp_reaper_track_common.lua"))(
        json_module, check, harness.guid_pattern())
end

return harness
