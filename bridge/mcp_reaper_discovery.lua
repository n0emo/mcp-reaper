local json, check, runtime, common, submodule, store = ...
local handlers = {}
local current
local build = reaper.GetAppVersion()
local max_help_bytes = 16 * 1024 * 1024
local max_action_index = 100000
local max_page_bytes = 3 * 1024 * 1024

local function trim(value)
    return value:match("^%s*(.-)%s*$")
end

local function text(value)
    if common then return common.utf8_string(value) end
    return utf8.len(value) and value or ""
end

local function fnv1a64(bytes)
    local hash = 0xcbf29ce484222325
    for index = 1, #bytes do
        hash = (hash ~ bytes:byte(index)) * 0x100000001b3
    end
    return string.format("fnv1a64:%016x", hash)
end

local entities = {amp = "&", lt = "<", gt = ">", quot = '"', apos = "'", nbsp = " "}
local function decode_html(value)
    return text(trim((value:gsub("<[^>]+>", ""):gsub("&([%w#]+);", function(entity)
        local hex = entity:match("^#[xX]([%x]+)$")
        local code = tonumber(entity:match("^#(%d+)$")) or (hex and tonumber(hex, 16))
        if code and code > 0 and code <= 0x10ffff and (code < 0xd800 or code > 0xdfff) then
            return utf8.char(code)
        end
        return entities[entity]
    end):gsub("%s+", " "))))
end

local function elements(span, is_result)
    if span == "" then return json.array() end
    local output, depth = json.array(), 0
    local buffer, optional
    local function flush()
        if not buffer then return true end
        local token = trim(table.concat(buffer))
        buffer = nil
        if token == "" then return false end
        local explicit_optional = token:match("^optional%s+(.+)$")
        if explicit_optional then token, optional = explicit_optional, true end
        local kind, name = token:match("^(%S+)%s+([%w_]+)$")
        if not kind then
            if token:match("^[%w_]+$") then
                if is_result or token == "function" then kind = token else name = token end
            elseif token:match('^"[%w_]+"$') then
                kind, name = "string", token:sub(2, -2)
            elseif token:match("^[%w_]+=[%w_.-]+$") then
                name = token:match("^(.-)=")
            elseif token ~= "..." then
                return false
            end
        end
        output[#output + 1] = {type = kind or json.null, name = name or json.null,
            optional = optional, variadic = token == "..."}
        return true
    end
    for index = 1, #span do
        local char = span:sub(index, index)
        if char == "[" then
            if not flush() then return nil end
            depth = depth + 1
        elseif char == "]" then
            if not flush() then return nil end
            depth = depth - 1
            if depth < 0 then return nil end
        elseif char == "," then
            if not flush() then return nil end
        elseif buffer or not char:match("%s") then
            if not buffer then buffer, optional = {}, depth > 0 end
            buffer[#buffer + 1] = char
        end
    end
    if not flush() or depth ~= 0 then return nil end
    return output
end

local function descriptor(signature, standard)
    signature = trim(signature)
    if #signature > 2048 then return nil end
    local prefix, qualified, arguments = signature:match("^(.-)([%w_.{}]+)(%b())$")
    if not qualified then return nil end
    qualified = qualified:gsub("[{}]", "")
    local returns = trim(prefix):gsub("%s*=$", "")
    returns = returns ~= "" and returns or nil
    arguments = arguments:sub(2, -2)
    return qualified, {signature = signature, arguments = arguments, returns = returns or json.null,
        parameters = elements(arguments, false) or json.null,
        results = returns and (elements(returns, true) or json.null) or (standard and json.array() or json.null)}
end

local history = submodule("mcp_reaper_discovery_history.lua", json, check, store)
local manifests = submodule("mcp_reaper_discovery_manifests.lua", json, check, fnv1a64, function(signature)
    return descriptor(signature, true)
end)

local function help_deprecation(block)
    local fragment = block:gsub([=[<div class=["'][cepl]_func["']>.-</div>]=], "")
    for line in (fragment .. "<br>"):gmatch("(.-)<[bB][rR]%s*/?>") do
        local decoded = decode_html(line)
        local lower = decoded:lower()
        local marker = lower:match("^deprecated%f[%A]()") or lower:match("[%.%)]%s+deprecated%f[%A]()")
            or lower:match("%f[%a]is%s+deprecated%f[%A]()")
        if marker then
            local replacement
            for anchor in line:gmatch([=[href=["']#([%w_]+)["']]=]) do
                if replacement and replacement ~= anchor then replacement = nil; break end
                replacement = anchor
            end
            return {message = text(decoded:sub(1, 512)), replacement = replacement and "reaper." .. replacement or nil}
        end
    end
end

local function load_help(path)
    local file = io.open(path, "rb")
    if not file then return nil, "Could not read the ReaScript help file." end
    local bytes = file:read(max_help_bytes + 1)
    file:close()
    if not bytes or #bytes > max_help_bytes then return nil, "ReaScript help exceeds the size limit or is empty." end
    local generated_build = bytes:match("Generated by REAPER v([^<\r\n]+)")
    if not generated_build or trim(generated_build) ~= build then
        return nil, "ReaScript help does not identify the running REAPER build."
    end
    local entries = {}
    local function collect(pattern, standard)
        for line in bytes:gmatch(pattern) do
            local qualified, entry = descriptor(decode_html(line), standard)
            if qualified and (qualified:match("^reaper%.") or qualified:match("^gfx%.")) then
                local item = entries[qualified]
                if not item then
                    item = {declaration = entry, signatures = json.array()}
                    entries[qualified] = item
                end
                local seen = false
                for _, candidate in ipairs(item.signatures) do seen = seen or candidate.signature == entry.signature end
                if not seen then
                    if #item.signatures > 0 then item.declaration = nil end
                    if #item.signatures < 8 then
                        item.signatures[#item.signatures + 1] = {source = "local_help", signature = entry.signature}
                    end
                end
            end
        end
    end
    collect("Lua:%s*</span>%s*<code>(.-)</code>", true)
    collect("Lua:%s*<code>(.-)</code>", false)
    if not entries["reaper.GetAppVersion"] then return nil, "No supported Lua signature catalog was found in ReaScript help." end
    local last_name, last_end
    local function deprecation(name, start, finish)
        local entry = entries["reaper." .. name] or entries[name]
        if entry then entry.deprecated = help_deprecation(bytes:sub(start, finish)) end
    end
    for start, name, finish in bytes:gmatch([[()<a name=["']([%w_.]+)["']><hr[^>]*></a>()]]) do
        if last_name then deprecation(last_name, last_end, start - 1) end
        last_name, last_end = name, finish
    end
    if last_name then deprecation(last_name, last_end) end
    return {entries = entries, provenance = {source = "local_help", reaper_build = build,
        help_build = trim(generated_build), digest = fnv1a64(bytes), help_path = text(path)}}
end

local function find_help(paths)
    for _, path in ipairs(paths) do
        local help = load_help(path)
        if help then return help end
    end
end

local function local_help()
    local root = reaper.GetResourcePath()
    local paths = {root .. "/reascripthelp.html", root .. "/Docs/reascripthelp.html"}
    local function include(directory)
        if directory and directory ~= "" then paths[#paths + 1] = directory .. "/reascripthelp.html" end
    end
    for _, variable in ipairs({"TMPDIR", "TEMP", "TMP"}) do include(os.getenv(variable)) end
    if package.config:sub(1, 1) == "/" then include("/tmp") end
    return find_help(paths)
end

local extensions = {
    {id = "sws", name = "SWS Extension", prefixes = {"CF_", "SNM_", "BR_", "FNG_", "NF_", "ULT_", "Xenakios_", "SN_", "GR_"},
        plugin = "^reaper_sws", probes = {"CF_GetSWSVersion", "SNM_GetIntConfigVar", "BR_GetMouseCursorContext"},
        version = "CF_GetSWSVersion"},
    {id = "js_reascriptapi", name = "js_ReaScriptAPI", prefixes = {"JS_"},
        plugin = "^reaper_js_reascriptapi", probes = {"JS_ReaScriptAPI_Version", "JS_Window_Find"}, version = "JS_ReaScriptAPI_Version"},
    {id = "reaimgui", name = "ReaImGui", prefixes = {"ImGui_"},
        plugin = "^reaper_imgui", probes = {"ImGui_GetVersion", "ImGui_CreateContext"},
        version = "ImGui_GetVersion", version_return = 3},
    {id = "reapack", name = "ReaPack", prefixes = {"ReaPack_"},
        plugin = "^reaper_reapack", probes = {"ReaPack_GetVersion", "ReaPack_GetOwner"}, version = "ReaPack_GetVersion"},
}

local function collect_extensions(manifest)
    local rows = {}
    for _, spec in ipairs(extensions) do
        local evidence = json.array()
        for _, name in ipairs(spec.probes) do
            if type(reaper[name]) == "function" then evidence[#evidence + 1] = "reaper." .. name end
        end
        local version = json.null
        if type(reaper[spec.version]) == "function" then
            local result = table.pack(pcall(reaper[spec.version]))
            local value = result[(spec.version_return or 1) + 1]
            if result[1] and ((type(value) == "string" and value ~= "") or type(value) == "number") then
                version = text(tostring(value))
            end
        end
        rows[spec.id] = {id = spec.id, name = spec.name, available = #evidence > 0, installed = #evidence > 0, version = version,
            evidence = evidence, api_count = 0}
    end
    local directory = reaper.GetResourcePath() .. "/UserPlugins"
    local files = {}
    reaper.EnumerateFiles(directory, -1)
    for index = 0, 100000 do
        local name = reaper.EnumerateFiles(directory, index)
        if not name or name == "" then break end
        check(index < 100000, "The REAPER UserPlugins directory exceeds the inventory limit.")
        files[#files + 1] = name
    end
    table.sort(files)
    for _, name in ipairs(files) do
        local lower = name:lower()
        local suffix = lower:match("^reaper_.+%.([a-z]+)$")
        if suffix == "dll" or suffix == "so" or suffix == "dylib" then
            local row
            for _, spec in ipairs(extensions) do
                if lower:match(spec.plugin) then row = rows[spec.id]; break end
            end
            if not row then
                local id = "file:" .. text(name)
                row = {id = id, name = text(name), available = false, api_count = 0,
                    version = json.null, evidence = json.array()}
                rows[id] = row
            end
            row.installed = true
            row.evidence[#row.evidence + 1] = "file:" .. text(directory .. "/" .. name)
        end
    end
    for _, module in ipairs(manifest.modules) do
        local row = rows[module.id]
        if not row then
            row = {id = module.id, name = module.name, available = false, installed = false, api_count = 0,
                version = json.null, evidence = json.array()}
            rows[module.id] = row
        end
        row.evidence[#row.evidence + 1] = "manifest:" .. module.path
    end
    return rows
end

local known_reaper = {
    AddRemoveReaScript = true, APIExists = true, CountTracks = true, EnumProjects = true, GetAppVersion = true,
    GetMasterTrack = true, GetOS = true, GetResourcePath = true, GetTrack = true, GetTrackGUID = true, GetTrackName = true,
    Main_OnCommand = true, NamedCommandLookup = true, ReverseNamedCommandLookup = true, SectionFromUniqueID = true,
    ValidatePtr2 = true, atexit = true, defer = true, get_action_context = true, gmem_attach = true, gmem_read = true,
    gmem_write = true, kbd_enumerateActions = true, new_array = true, runloop = true, set_action_options = true,
    time_precise = true,
}

local function classify(name, ext)
    if known_reaper[name] then return "reaper" end
    for _, spec in ipairs(extensions) do
        if ext[spec.id].available then
            for _, prefix in ipairs(spec.prefixes) do
                if name:sub(1, #prefix) == prefix then return spec.id end
            end
        end
    end
    return "unknown"
end

local array_methods = {"clear", "convolve", "copy", "fft", "fft_real", "get_alloc", "ifft", "ifft_real",
    "multiply", "resize", "table"}
local function array_method(sample, name)
    if not sample then return false end
    local ok, method = pcall(function() return sample[name] end)
    return ok and type(method) == "function"
end

local lifecycle = {atexit = true, defer = true, runloop = true, set_action_options = true}
local objects = {
    {"track-fx", {"TrackFX"}}, {"take-fx", {"TakeFX"}}, {"midi-editor", {"MIDIEditor"}}, {"midi", {"MIDI"}},
    {"take", {"MediaItemTake", "Take", "ActiveTake"}}, {"item", {"MediaItem", "SelectedMediaItem"}},
    {"track", {"MediaTrack", "SelectedTrack", "MasterTrack", "Track"}}, {"audio-accessor", {"AudioAccessor"}},
    {"envelope", {"TrackEnvelope", "Envelope", "AutomationItem"}}, {"project", {"Project", "Proj", "Tempo", "TimeMap"}},
    {"application", {"AppVersion", "OS", "ResourcePath", "ExePath"}}, {"action", {"NamedCommand", "Main_OnCommand", "Section"}},
}
local operations = {
    {"read-write", {"GetSet"}}, {"read", {"Get", "Count", "Is", "Has"}}, {"list", {"Enum"}},
    {"create", {"Create", "Add", "Insert", "new_"}}, {"write", {"Set", "Update", "Move"}},
    {"delete", {"Delete", "Remove", "Destroy"}},
}

local function prefixed(name, groups)
    for _, group in ipairs(groups) do
        for _, prefix in ipairs(group[2]) do
            if name:sub(1, #prefix) == prefix then return group[1], name:sub(#prefix + 1) end
        end
    end
    return nil, name
end

local function classification(namespace, name, callable, available, module)
    local operation, rest = prefixed(name, operations)
    local object = namespace == "gfx" and "graphics" or namespace == "reaper.array" and "array" or prefixed(rest, objects)
    local contexts = json.array()
    if available then
        if callable then contexts[#contexts + 1] = "bridge" end
        contexts[#contexts + 1] = "native-script"
        if namespace == "gfx" then contexts[#contexts + 1] = "graphics" end
        if object == "midi-editor" then contexts[#contexts + 1] = "midi-editor" end
    end
    if module then
        return module.object or object or json.null, module.operation or operation or json.null, module.contexts or contexts
    end
    return object or json.null, operation or json.null, contexts
end

local supported_namespaces = {reaper = true, gfx = true, ["reaper.array"] = true}
local function collect_apis(help, ext, manifest)
    local rows = {}
    local runtime_provenance = {source = "runtime", reaper_build = build, help_build = json.null,
        digest = json.null, help_path = json.null}
    local function add(namespace, name, available)
        local qualified = namespace .. "." .. name
        local provider = namespace == "reaper" and classify(name, ext) or supported_namespaces[namespace] and "reaper" or "unknown"
        local adapter = runtime.api_adapter(namespace, name)
        local installed = help and help.entries[qualified]
        local supplied = manifest.entries[qualified]
        local metadata = supplied and supplied.metadata
        if adapter and provider == "unknown" then provider = adapter.provider end
        if supplied and provider == "unknown" then provider = supplied.module.id end
        local row = {namespace = namespace, name = name, provider = provider, available = available,
            callable = available and supported_namespaces[namespace] == true and (namespace ~= "reaper" or not lifecycle[name]),
            call_limitation = json.null,
            signature = json.null, arguments = json.null, returns = json.null, parameters = json.null,
            results = json.null, provenance = installed and help.provenance or runtime_provenance,
            signature_discrepancies = json.array(), examples = metadata and metadata.examples or json.array(),
            deprecated = installed and installed.deprecated or metadata and metadata.deprecated or json.null,
            adapter = adapter or json.null}
        row.object, row.operation, row.contexts = classification(namespace, name, row.callable, available, metadata)
        local declaration = installed and installed.declaration or not installed and supplied and supplied.declaration
        if declaration then for key, value in pairs(declaration) do row[key] = value end end
        if supplied then
            local provenance = {}
            for key, value in pairs(row.provenance) do provenance[key] = value end
            if not installed then provenance.source = "module_manifest" end
            provenance.manifest_path = supplied.module.path
            provenance.manifest_digest = supplied.module.digest
            row.provenance = provenance
        end
        local custom = supplied and supplied.declaration
        if installed and (#installed.signatures > 1 or custom and installed.signatures[1].signature ~= custom.signature) then
            for _, candidate in ipairs(installed.signatures) do row.signature_discrepancies[#row.signature_discrepancies + 1] = candidate end
            if custom then
                row.signature_discrepancies[#row.signature_discrepancies + 1] = {source = "module_manifest", signature = custom.signature}
            end
        end
        if not available then
            row.call_limitation = supported_namespaces[namespace] and "The catalog entry has no matching runtime export."
                or "Module manifests document symbols for trusted scripts in their own Lua context."
        elseif not row.callable then
            row.call_limitation = "Use managed Lua jobs or native scripts for ReaScript lifecycle operations."
        elseif namespace == "reaper.array" then
            row.call_limitation = "The first wire argument must be a reaper.array handle."
        end
        if available and ext[provider] then ext[provider].api_count = ext[provider].api_count + 1 end
        rows[qualified] = row
    end
    for _, namespace in ipairs({"reaper", "gfx"}) do
        for name, value in pairs(_G[namespace] or {}) do
            if type(name) == "string" and type(value) == "function" then add(namespace, name, true) end
        end
    end
    local sample
    if type(reaper.new_array) == "function" then
        sample = reaper.new_array(1)
        for _, name in ipairs(array_methods) do
            if array_method(sample, name) then add("reaper.array", name, true) end
        end
    end
    if help then
        for qualified in pairs(help.entries) do
            if not rows[qualified] then
                local namespace, name = qualified:match("^(.+)%.([%w_]+)$")
                if supported_namespaces[namespace] then
                    add(namespace, name, namespace == "reaper.array" and array_method(sample, name))
                end
            end
        end
    end
    local documented = {}
    for qualified in pairs(manifest.entries) do documented[#documented + 1] = qualified end
    table.sort(documented)
    for _, qualified in ipairs(documented) do
        local entry = manifest.entries[qualified]
        if not rows[qualified] then
            local namespace, name = entry.metadata.namespace, entry.metadata.name
            add(namespace, name, namespace == "reaper.array" and array_method(sample, name))
        end
        local api = rows[qualified]
        local provider = ext[api.provider]
        if api.available and api.provider == entry.module.id and provider and not provider.available then
            provider.evidence[#provider.evidence + 1] = "manifest_export:" .. qualified
        end
    end
    return rows
end

local section_names = {
    [0] = "Main", [100] = "Main (alt recording)", [32060] = "MIDI Editor",
    [32061] = "MIDI Event List Editor", [32062] = "MIDI Inline Editor",
    [32063] = "Media Explorer", [32065] = "Crossfade Editor",
}
local section_contexts = {
    [100] = "main-alt-recording", [32060] = "midi-editor", [32061] = "midi-event-list",
    [32062] = "midi-inline-editor", [32063] = "media-explorer", [32065] = "crossfade-editor",
}

local function collect_actions()
    local rows = {}
    for section_id = 0, 0xffff do
        local section = reaper.SectionFromUniqueID(section_id)
        if section then
            local section_name = section_names[section_id]
                or (section_id >= 1 and section_id <= 16 and ("Main (alt-%d)"):format(section_id))
                or ("Section %d"):format(section_id)
            for index = 0, max_action_index do
                local command, name = reaper.kbd_enumerateActions(section, index)
                if not command or command <= 0 then break end
                check(index < max_action_index, "A REAPER action section exceeds the inventory limit.")
                local named = reaper.ReverseNamedCommandLookup(command)
                if named and named ~= "" and named:sub(1, 1) ~= "_" then named = "_" .. named end
                rows[("%05d:%010d"):format(section_id, command)] = {section_id = section_id, section_name = section_name,
                    command_id = command, name = text(name or ""), named_command = named and named ~= "" and text(named) or json.null,
                    context = section_contexts[section_id] or (section_id <= 16 and "main" or "section-" .. section_id)}
            end
        end
    end
    return rows
end

local categories = {"apis", "actions", "extensions"}
local platform = text(reaper.GetOS())
local function architecture()
    local identity = (platform .. "/" .. build):lower()
    if identity:find("arm64", 1, true) or identity:find("aarch64", 1, true) then return "arm64" end
    if identity:find("armv7", 1, true) then return "armv7" end
    if platform == "Win64" or platform == "OSX64" or identity:find("x86_64", 1, true)
        or identity:match("/x64$") then return "x86_64" end
    if platform == "Win32" or platform == "OSX32" or identity:find("i686", 1, true) then return "x86" end
    return "unknown"
end

local profile_key = fnv1a64(reaper.GetResourcePath() .. "\0" .. (reaper.get_ini_file and reaper.get_ini_file() or ""))
local identity = {reaper_build = build, platform = platform, architecture = architecture(),
    lua_version = _VERSION, bridge_version = store.bridge_version}

local function snapshot(help, manifest)
    local ext = collect_extensions(manifest)
    local rows = {apis = collect_apis(help, ext, manifest), actions = collect_actions(), extensions = ext}
    local result = {rows = rows, ordered = {}, counts = {}}
    for _, category in ipairs(categories) do
        local keys = {}
        for key in pairs(rows[category]) do keys[#keys + 1] = key end
        table.sort(keys)
        result.ordered[category] = keys
        result.counts[category] = #keys
    end
    return result
end

local function qualification(data, manifest)
    local reaper_profile = {id = "reaper", name = "REAPER", availability = "runtime_export", version = build,
        evidence = json.array({"reaper.GetAppVersion", "reaper.GetOS"}), api_count = 0, callable_api_count = 0,
        qualification = "version_probe_passed"}
    local providers = json.array({reaper_profile})
    local callable, runtime_exports = {}, {}
    for _, api in pairs(data.rows.apis) do
        if api.callable then callable[api.provider] = (callable[api.provider] or 0) + 1 end
        if api.available then runtime_exports[api.provider] = (runtime_exports[api.provider] or 0) + 1 end
    end
    reaper_profile.api_count, reaper_profile.callable_api_count = runtime_exports.reaper or 0, callable.reaper or 0
    local declared = {}
    for _, module in ipairs(manifest.modules) do declared[module.id] = true end
    for _, id in ipairs(data.ordered.extensions) do
        local row = data.rows.extensions[id]
        local availability = row.available and "runtime_export" or row.installed and "installed_only"
            or declared[id] and "manifest_only" or "absent"
        providers[#providers + 1] = {id = id, name = row.name, availability = availability, version = row.version,
            evidence = row.evidence, api_count = row.api_count, callable_api_count = callable[id] or 0,
            qualification = row.version ~= json.null and "version_probe_passed" or "unverified"}
    end
    if runtime_exports.unknown then
        providers[#providers + 1] = {id = "unknown", name = "Unattributed Lua exports", availability = "runtime_export",
            version = json.null, evidence = json.array(), api_count = runtime_exports.unknown,
            callable_api_count = callable.unknown or 0, qualification = "unverified"}
    end
    local profile = {revision = data.revision, counts = data.counts, providers = providers,
        manifests = manifest.modules, manifest_errors = manifest.errors}
    for key, value in pairs(identity) do profile[key] = value end
    return profile
end

local function previous_inventory()
    if current then return current end
    local index, artifact = history.latest(profile_key)
    if index then
        return {revision = index.inventory.revision, inventory = index.inventory, generation = index.generation,
            rows = artifact.catalogs, packed_actions = artifact.packed_actions,
            profile = artifact.qualification, config = index.config}
    end
end

local function count_changes(before, after)
    if before == after then return 0, 0, 0 end
    local added, removed, changed = 0, 0, 0
    for key, record in pairs(after) do
        if not before[key] then added = added + 1 elseif not history.same(before[key], record) then changed = changed + 1 end
    end
    for key in pairs(before) do if not after[key] then removed = removed + 1 end end
    return added, removed, changed
end

local function refresh(args)
    local previous = previous_inventory()
    local config = {profile_key = profile_key, help_path = args.help_path or previous and previous.config.help_path or json.null,
        manifest_paths = args.manifest_paths or previous and previous.config.manifest_paths or json.array()}
    local manifest = manifests.read(config.manifest_paths, args.manifest_paths ~= nil)
    local help, problem
    if config.help_path ~= json.null then help, problem = load_help(config.help_path) end
    if args.help_path then check(help, problem) end
    help = help or local_help()
    local next = snapshot(help, manifest)
    local added, removed, changed = {}, {}, {}
    local dirty = previous == nil or not history.same(config, previous.config)
    if previous then
        for key, value in pairs(identity) do dirty = dirty or previous.inventory[key] ~= value end
        local profile = previous.profile or {}
        dirty = dirty or not history.same(manifest.modules, profile.manifests) or not history.same(manifest.errors, profile.manifest_errors)
    end
    for _, category in ipairs(categories) do
        local before = previous and previous.rows[category] or {}
        local after = next.rows[category]
        if category == "actions" and previous and previous.packed_actions then
            next.packed_actions = history.pack_actions(after, next.ordered.actions)
            if previous.packed_actions == next.packed_actions then
                before = after
            else
                before = history.previous_actions(previous.inventory, previous.packed_actions)
            end
        end
        local a, r, c = count_changes(before, after)
        added[category], removed[category], changed[category] = a, r, c
        dirty = dirty or a + r + c > 0
    end
    next.revision = dirty and reaper.genGuid() or previous.revision
    next.config, next.profile = config, qualification(next, manifest)
    if dirty then
        next.generation = previous and previous.generation + 1 or 1
        next.inventory = {revision = next.revision, previous_revision = previous and previous.revision or json.null,
            captured_unix_ms = os.time() * 1000, counts = next.counts}
        for key, value in pairs(identity) do next.inventory[key] = value end
        history.write(next, help and help.provenance)
    else
        next.inventory, next.generation = previous.inventory, previous.generation
    end
    next.packed_actions = nil
    current = next
    return {revision = next.revision, previous_revision = previous and previous.revision or json.null,
        added = added, removed = removed, changed = changed}
end

local function catalog(expected)
    if not current then refresh({}) end
    check(expected == nil or expected == current.revision, "The REAPER inventory revision changed. Read the current inventory again.")
    return current
end

handlers.refresh_api_inventory = refresh
handlers.list_api_inventory_history = history.list

function handlers.get_api_qualification_profile(args)
    return catalog(args.expected_revision).profile
end

local function contains(query, ...)
    for index = 1, select("#", ...) do
        local value = select(index, ...)
        if type(value) == "string" and value:lower():find(query, 1, true) then return true end
    end
    return false
end

local function page(args, category, matches)
    local data = catalog(args.expected_revision)
    local entries, total, bytes = json.array(), 0, 0
    local offset, limit = args.offset or 0, args.limit or 50
    local query = (args.query or ""):lower()
    for _, key in ipairs(data.ordered[category]) do
        local row = data.rows[category][key]
        if matches(row, query) then
            if total >= offset and #entries < limit and bytes <= max_page_bytes then
                bytes = bytes + #json.encode(row) + 1
                if bytes <= max_page_bytes then entries[#entries + 1] = row end
            end
            total = total + 1
        end
    end
    local next_offset = offset + #entries
    return {revision = data.revision, total = total, offset = offset, entries = entries,
        next_offset = next_offset < total and next_offset or json.null}
end

function handlers.search_apis(args)
    return page(args, "apis", function(row, query)
        local context_matches = not args.context
        for _, context in ipairs(row.contexts) do context_matches = context_matches or context == args.context end
        return (not args.namespace or row.namespace == args.namespace) and (not args.provider or row.provider == args.provider)
            and (not args.object or row.object == args.object) and (not args.operation or row.operation == args.operation)
            and (args.available == nil or row.available == args.available) and context_matches
            and contains(query, row.namespace .. "." .. row.name, row.provider, row.signature, row.object, row.operation)
    end)
end

function handlers.search_actions(args)
    return page(args, "actions", function(row, query)
        return (not args.section_id or row.section_id == args.section_id) and (not args.context or row.context == args.context)
            and contains(query, row.name, row.section_name, tostring(row.command_id), row.named_command)
    end)
end

function handlers.search_extensions(args)
    return page(args, "extensions", function(row, query)
        if args.available ~= nil and row.available ~= args.available then return false end
        if contains(query, row.id, row.name, row.version) then return true end
        for _, item in ipairs(row.evidence) do if contains(query, item) then return true end end
        return false
    end)
end

local function find_api(args)
    local data = catalog(args.expected_revision)
    local namespace = args.namespace or "reaper"
    local row = data.rows.apis[namespace .. "." .. args.name]
    check(row, "The requested API is unavailable in the REAPER inventory.")
    return row, data.revision
end

function handlers.describe_api(args)
    local api, revision = find_api(args)
    return {revision = revision, api = api}
end

local primitive_types = {boolean = true, string = true, number = true, ["function"] = true, table = true}
local function check_parameters(api, inputs, first)
    if api.provenance.source ~= "local_help" or not json.is_array(api.parameters) then return end
    for index, parameter in ipairs(api.parameters) do
        local position = first + index - 1
        local kind, value = parameter.type, inputs[position]
        if value ~= nil and not parameter.variadic then
            if primitive_types[kind] then
                check(type(value) == kind, ("Wire argument %d must be a Lua %s."):format(position, kind))
            elseif kind == "integer" then
                check(type(value) == "number" and math.tointeger(value) ~= nil,
                    ("Wire argument %d must be a Lua integer or an exact integral float."):format(position))
            end
        end
    end
end

function handlers.call_api(args, target)
    local api = find_api(args)
    check(api.callable, api.call_limitation)
    local callback
    if api.namespace == "reaper.array" then
        callback = function(receiver, ...)
            return receiver[api.name](...)
        end
    else
        callback = _G[api.namespace][api.name]
        check(type(callback) == "function", "The requested API was removed. Refresh the REAPER inventory.")
    end
    return runtime.call_api(callback, args.args, target, function(inputs)
        local first = 1
        if api.namespace == "reaper.array" then
            local receiver = inputs[1]
            local metatable = type(receiver) == "userdata" and getmetatable(receiver)
            check(type(metatable) == "table" and metatable.__name == "reaper.array",
                "The first wire argument must be a reaper.array handle.")
            check(array_method(receiver, api.name), "The requested array method is unavailable.")
            first = 2
        end
        check_parameters(api, inputs, first)
    end, api.namespace, api.name)
end

return handlers
