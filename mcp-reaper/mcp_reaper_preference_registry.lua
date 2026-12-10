-- Reviewed production preference registry (version 1).
--
-- This table is deliberately empty. A key is added only after the complete
-- per-key qualification record exists for the exact profile, inventory
-- revision and provider version. A read-only entry still requires its read
-- qualification and exposes an empty write_modes table; runtime/persist modes
-- require their own executable effect and restart evidence. The historical
-- undomaxmem read is not a qualification and must not be promoted from this
-- file.
--
-- Keep this module a pure data table. The runtime validates it defensively but
-- never accepts a caller-supplied registry through an MCP tool. Pass the
-- bridge JSON module when building the table if an unambiguous empty array is
-- needed for a schema check.
local json = ...
local entries = {}
if type(json) == "table" and type(json.array) == "function" then entries = json.array() end

return {
    schema_version = 1,
    profile_id = "unqualified",
    inventory_revision = "unqualified",
    registry_revision = "v1-empty",
    entries = entries,
}
