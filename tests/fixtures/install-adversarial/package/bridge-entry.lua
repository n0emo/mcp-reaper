-- fixture bridge entry {{VERSION}}
local version = "{{VERSION}}"

if type(reaper) == "table" then
  return { name = "mcp-reaper", version = version, entry = true }
end

return { name = "mcp-reaper", version = version, entry = true }
