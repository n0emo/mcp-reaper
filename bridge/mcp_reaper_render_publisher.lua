-- Use the same installed and archive layouts as the executable-path action.
-- Copy and hash off the REAPER thread. Only execute the checked private copy.
local directory, transaction, binding, version, json, quote = ...
local resolver = assert(loadfile(directory .. "mcp_reaper_show_executable_path.lua"))({})
local resolved = resolver.resolve({script_dir = directory, json = json})
if not resolved.ok then error(resolved.error, 0) end
local manifest = resolved.record
local expected_path = resolved.installed and "bin/mcp-reaper" or "mcp-reaper"
if manifest.path ~= expected_path or manifest.bridge_version ~= version
    or type(manifest.build) ~= "table" or manifest.build.version ~= version
    or manifest.build.target ~= resolved.target
    or type(manifest.sha256) ~= "string" or #manifest.sha256 ~= 64
    or not manifest.sha256:match("^[0-9a-f]+$")
    or type(manifest.bytes) ~= "number" or math.type(manifest.bytes) ~= "integer"
    or manifest.bytes <= 0 or manifest.bytes > 134217728 then
    error("The managed render executable manifest is invalid or mismatched. Reinstall the complete package.", 0)
end

return "transaction=" .. quote(transaction) .. "\nsource=" .. quote(resolved.executable)
    .. "\nmanifest=" .. quote(resolved.manifest) .. "\nexpected=" .. quote(manifest.sha256)
    .. "\nsize=" .. tostring(manifest.bytes) .. "\nbinding=" .. quote(binding) .. "\n" .. [=[
PATH=/usr/bin:/bin
export PATH
umask 077
cd "$transaction" || exit 1
fail() {
    printf '%sfailed\n%s\n' "$binding" "$1" > publisher.failure &&
        mv -f publisher.failure status
    exit 1
}
exec >publisher.log 2>&1
uid=$(id -u) || fail 'Could not verify the render executable owner.'
for path in "$manifest" "$source" "${manifest%/*}" "${source%/*}"; do
    [ -n "$(find "$path" -prune ! -type l -user "$uid" ! -perm -020 ! -perm -002 -print)" ] ||
        fail 'The render package has unsafe ownership or permissions.'
done
[ -f "$source" ] && [ -x "$source" ] && [ -f "$manifest" ] ||
    fail 'The bundled render executable is unavailable.'
(set -C; head -c "$((size + 1))" < "$source" > publisher.exec) ||
    fail 'Could not prepare the private render executable.'
[ "$(wc -c <publisher.exec)" -eq "$size" ] ||
    fail 'The render executable size differs from its manifest.'
if [ -x /usr/bin/sha256sum ]; then
    digest=$(/usr/bin/sha256sum <publisher.exec) || fail 'Could not hash the render executable.'
else
    digest=$(/usr/bin/openssl dgst -sha256 -r <publisher.exec) || fail 'Could not hash the render executable.'
fi
[ "${digest%% *}" = "$expected" ] || fail 'The render executable digest differs from its manifest.'
chmod 500 publisher.exec || fail 'Could not prepare the private render executable.'
exec ./publisher.exec render-publisher "$transaction"
]=]
