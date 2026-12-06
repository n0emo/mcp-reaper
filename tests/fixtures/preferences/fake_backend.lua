-- Deterministic native state used only by scripts/test-preferences.py.
-- This file is outside every shipped registry and is never loaded by the bridge.
local M = {}

local function copy(value)
    if type(value) ~= "table" then return value end
    local result = {}
    for key, item in pairs(value) do result[key] = copy(item) end
    return result
end

local function count(t)
    local n = 0
    for _ in pairs(t) do n = n + 1 end
    return n
end

function M.count(t)
    return count(t)
end

function M.copy(value)
    return copy(value)
end

-- opts:
--   name, ini_path, profile_id, inventory_revision
--   values[name]=text, missing[name]=true
--   scopes[name]="global"|"project"
--   set_codes[name]=integer, set_mutates[name]=false
--   get_sequences[name]={{success,text},...}
--   get_throws / set_throws / sws_get_throws / sws_set_throws
--   get_hook(name) -> success,text
--   set_hook(name,value,mode) -> may mutate backend or raise
--   sws = {ints={}, doubles={}, sentinels={}}
--   available = {core_get,core_set,sws_int,sws_double}
--   projects = {"p1","p2"}, active_project
function M.new(opts)
    opts = opts or {}
    local backend = {
        name = opts.name or "fake",
        ini_path = opts.ini_path or "/tmp/disposable/./reaper.ini",
        profile_id = opts.profile_id or "fixture-profile",
        inventory_revision = opts.inventory_revision or "fixture-inventory-1",
        values = copy(opts.values or {}),
        missing = copy(opts.missing or {}),
        scopes = copy(opts.scopes or {}),
        set_codes = copy(opts.set_codes or {}),
        set_mutates = copy(opts.set_mutates or {}),
        get_sequences = copy(opts.get_sequences or {}),
        get_throws = copy(opts.get_throws or {}),
        set_throws = copy(opts.set_throws or {}),
        sws_get_throws = copy(opts.sws_get_throws or {}),
        sws_set_throws = copy(opts.sws_set_throws or {}),
        sws = copy(opts.sws or {}),
        projects = copy(opts.projects or {"project-1", "project-2"}),
        active_project = opts.active_project or "project-1",
        project_values = copy(opts.project_values or {}),
        calls = {get = {}, set = {}, sws_get = {}, sws_set = {}},
        project_mutations = 0,
        project_switches = 0,
        get_hook = opts.get_hook,
        set_hook = opts.set_hook,
        versions = copy(opts.versions or {}),
        provider_version = opts.provider_version or "fixture-7.86",
        available = opts.available or {core_get = true, core_set = true, sws_int = true, sws_double = true},
    }
    for _, project in ipairs(backend.projects) do
        backend.project_values[project] = backend.project_values[project] or {}
    end

    function backend:active()
        return self.active_project
    end

    function backend:select_project(project)
        assert(self.project_values[project], "unknown fake project")
        if self.active_project ~= project then
            self.active_project = project
            self.project_switches = self.project_switches + 1
        end
        return true
    end

    function backend:get_config_var_string(name)
        self.calls.get[#self.calls.get + 1] = {name = name}
        if self.get_hook then
            local ok, success, text = pcall(self.get_hook, name, self)
            if not ok then error(success, 0) end
            if success ~= nil then return success, text end
        end
        if self.get_throws[name] then error("fake core getter raised for " .. name, 0) end
        local sequence = self.get_sequences[name]
        if sequence and #sequence > 0 then
            local row = table.remove(sequence, 1)
            if row.throws then error(row.throws, 0) end
            return row[1], row[2]
        end
        if self.missing[name] then return false, "" end
        local value = self.values[name]
        if value == nil then return true, "" end
        return true, tostring(value)
    end

    function backend:set_config_var_string(name, value, persist)
        self.calls.set[#self.calls.set + 1] = {
            name = name, value = value, persist = persist, boundary = true,
            active_project = self.active_project,
        }
        if self.set_throws[name] then error("fake core setter raised for " .. name, 0) end
        local code = self.set_codes[name] or 1
        if self.scopes[name] == "project" then
            local project = self.active_project
            self.project_values[project][name] = value
            self.project_mutations = self.project_mutations + 1
            code = self.set_codes[name] or 2
        elseif self.set_mutates[name] ~= false then
            self.values[name] = value
        end
        if self.set_hook then
            local ok, problem = pcall(self.set_hook, name, value, persist, self)
            if not ok then error(problem, 0) end
        end
        return code
    end

    function backend:sws_int(name, sentinel)
        self.calls.sws_get[#self.calls.sws_get + 1] = {name = name, kind = "int"}
        if self.sws_get_throws[name] then error("fake SWS int getter raised", 0) end
        local value = self.sws.ints and self.sws.ints[name]
        if value == nil then return sentinel end
        return value
    end

    function backend:sws_double(name, sentinel)
        self.calls.sws_get[#self.calls.sws_get + 1] = {name = name, kind = "double"}
        if self.sws_get_throws[name] then error("fake SWS double getter raised", 0) end
        local value = self.sws.doubles and self.sws.doubles[name]
        if value == nil then return sentinel end
        return value
    end

    function backend:sws_set_int(name, value)
        self.calls.sws_set[#self.calls.sws_set + 1] = {name = name, value = value, kind = "int"}
        if self.sws_set_throws[name] then error("fake SWS int setter raised", 0) end
        if self.sws.set_int_result and self.sws.set_int_result[name] ~= nil then
            return self.sws.set_int_result[name]
        end
        self.sws.ints = self.sws.ints or {}
        self.sws.ints[name] = value
        return true
    end

    function backend:sws_set_double(name, value)
        self.calls.sws_set[#self.calls.sws_set + 1] = {name = name, value = value, kind = "double"}
        if self.sws_set_throws[name] then error("fake SWS double setter raised", 0) end
        if self.sws.set_double_result and self.sws.set_double_result[name] ~= nil then
            return self.sws.set_double_result[name]
        end
        self.sws.doubles = self.sws.doubles or {}
        self.sws.doubles[name] = value
        return true
    end

    function backend:get_ini_file()
        return self.ini_path
    end

    function backend:version(name)
        return self.versions[name] or self.provider_version
    end

    function backend:snapshot()
        return {
            name = self.name,
            ini_path = self.ini_path,
            profile_id = self.profile_id,
            inventory_revision = self.inventory_revision,
            values = copy(self.values),
            project_values = copy(self.project_values),
            active_project = self.active_project,
            project_mutations = self.project_mutations,
            project_switches = self.project_switches,
            get_count = #self.calls.get,
            set_count = #self.calls.set,
            sws_get_count = #self.calls.sws_get,
            sws_set_count = #self.calls.sws_set,
        }
    end

    function backend:reset_calls()
        self.calls = {get = {}, set = {}, sws_get = {}, sws_set = {}}
    end

    return backend
end

return M
