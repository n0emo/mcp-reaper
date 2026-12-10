local _, check, guid_pattern = ...
local common = {}
local session = reaper.genGuid()
local project_revisions = {}
local sequence = 0
local revision_mutated = false
local group

function common.finite(value)
    return type(value) == "number" and value == value and math.abs(value) < math.huge
end

function common.integer(value, minimum, maximum)
    return common.finite(value) and value % 1 == 0 and value >= minimum and value <= maximum
end

function common.guid(value)
    check(type(value) == "string" and value:match(guid_pattern), "Expected a REAPER GUID enclosed in braces.")
    return value:upper()
end

function common.active_project()
    local project = reaper.EnumProjects(-1)
    check(project, "There is no active REAPER project.")
    return project
end

function common.resolve(project, track_guid)
    local expected = common.guid(track_guid)
    local master = reaper.GetMasterTrack(project)
    local result
    if master and reaper.GetTrackGUID(master):upper() == expected then result = master end
    for index = 0, reaper.CountTracks(project) - 1 do
        local track = reaper.GetTrack(project, index)
        if reaper.GetTrackGUID(track):upper() == expected then
            check(not result, "The track GUID is ambiguous in the active project.")
            result = track
        end
    end
    check(result, "Track GUID was not found in the active project.")
    return result, expected
end

function common.project_revision(project)
    local master = reaper.GetTrackGUID(reaper.GetMasterTrack(project))
    local key = tostring(project)
    local entry = project_revisions[key]
    if not entry or entry.master ~= master then
        entry = {master = master, id = reaper.genGuid()}
        project_revisions[key] = entry
    end
    return table.concat({session, entry.id, reaper.GetProjectStateChangeCount(project), sequence}, "/")
end

function common.check_revision(project, expected_revision, required)
    if expected_revision == nil then
        check(not required, "expected_revision is required for edits.")
        return
    end
    check(type(expected_revision) == "string" and #expected_revision > 0 and #expected_revision <= 512, "Invalid expected_revision.")
    check(expected_revision == common.project_revision(project), "The REAPER project revision has changed. Read it again before editing.")
end

function common.invalidate_revision()
    sequence = sequence + 1
    revision_mutated = true
end

-- The bridge defers an edit reply by one deferred turn so REAPER can settle
-- its native state-change counter before a client reads the next revision.
function common.take_revision_mutation()
    local mutated = revision_mutated
    revision_mutated = false
    return mutated
end

function common.pagination(args)
    local offset, limit = args.offset, args.limit
    if offset == nil then offset = 0 end
    if limit == nil then limit = 128 end
    check(common.integer(offset, 0, 2147483647), "offset must be an integer from 0 to 2147483647.")
    check(common.integer(limit, 1, 256), "limit must be an integer from 1 to 256.")
    return offset, limit
end

function common.utf8_string(value)
    local _, invalid = utf8.len(value)
    if not invalid then return value end
    local parts, cursor = {}, 1
    while invalid do
        parts[#parts + 1] = value:sub(cursor, invalid - 1) .. utf8.char(0xfffd)
        cursor = invalid + 1
        _, invalid = utf8.len(value, cursor)
    end
    parts[#parts + 1] = value:sub(cursor)
    return table.concat(parts)
end

function common.edit(project, description, operation, rollback, verify_undo)
    if group then
        check(project == group.project, "An edit group cannot change project tabs.")
        if not group.open then
            reaper.Undo_OnStateChangeEx2(project, "Prior project changes", -1, -1)
            group.prior_state = reaper.GetProjectStateChangeCount(project)
            reaper.Undo_BeginBlock2(project)
            reaper.PreventUIRefresh(1)
            group.open = true
        end
        local result = operation()
        common.invalidate_revision()
        return result
    end
    -- Checkpoint any project changes made outside an undo block before this edit.
    reaper.Undo_OnStateChangeEx2(project, "Prior project changes", -1, -1)
    reaper.Undo_BeginBlock2(project)
    reaper.PreventUIRefresh(1)
    local ok, result = pcall(operation)
    local restored, failure = true
    local undo_description
    if not ok then
        if rollback then
            restored, failure = pcall(rollback)
        else
            -- Undo must target the block created here, never a previous user edit.
            undo_description = "MCP: Roll back failed edit " .. reaper.genGuid()
        end
    end
    reaper.PreventUIRefresh(-1)
    reaper.Undo_EndBlock2(project, undo_description or description, (ok or not restored or undo_description) and -1 or 0)
    if undo_description then
        restored, failure = pcall(function()
            check(reaper.Undo_CanUndo2(project) == undo_description and reaper.Undo_DoUndo2(project) > 0,
                "Native Undo could not restore the failed transaction.")
            if verify_undo then verify_undo() end
        end)
    end
    reaper.TrackList_AdjustWindows(false)
    reaper.UpdateArrange()
    if not restored then
        error(tostring(result) .. " REAPER could not restore the original state. Use Undo. " .. tostring(failure), 0)
    end
    if not ok then error(result, 0) end
    common.invalidate_revision()
    return result
end

function common.group_edit(project, description, operation)
    check(group == nil, "A project edit group is already running.")
    local current = {project = project}
    group = current
    local ok, completed = pcall(operation)
    group = nil
    if not current.open then return "not_needed", not ok and completed or nil, false end
    reaper.PreventUIRefresh(-1)

    local success = ok and completed == true
    local rollback_label = "MCP: Roll back edit request " .. reaper.genGuid()
    local finalized, rollback = pcall(function()
        reaper.Undo_EndBlock2(project, success and description or rollback_label, -1)
        if success then return "not_needed" end
        if reaper.Undo_CanUndo2(project) == rollback_label then
            return reaper.Undo_DoUndo2(project) > 0 and "restored" or "failed"
        end
        return reaper.GetProjectStateChangeCount(project) == current.prior_state and "not_needed" or "failed"
    end)
    reaper.TrackList_AdjustWindows(false)
    reaper.UpdateArrange()
    common.invalidate_revision()
    local has_undo = success and finalized and reaper.Undo_CanUndo2(project) == description
    if success and finalized and not has_undo and reaper.GetProjectStateChangeCount(project) ~= current.prior_state then
        return "unavailable", "REAPER applied the group without confirming its undo entry.", false
    end
    return finalized and rollback or "failed", not ok and completed or (not finalized and rollback or nil), has_undo
end

function common.in_edit_group()
    return group ~= nil
end

return common
