-- Windows render publication worker. Configuration is private JSON, never
-- interpolated into shell code. The bridge owns the renderer separately.
return [=[
param(
    [Parameter(Mandatory = $true)]
    [string]$Transaction
)
$ErrorActionPreference = 'Stop'
Add-Type -ReferencedAssemblies 'System.Web.Extensions' -TypeDefinition @'
using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32.SafeHandles;

public sealed class McpWindowsRenderPublisher {
    const uint FILE_READ_DATA = 0x00000001;
    const uint FILE_LIST_DIRECTORY = 0x00000001;
    const uint FILE_WRITE_DATA = 0x00000002;
    const uint FILE_ADD_FILE = 0x00000002;
    const uint FILE_ADD_SUBDIRECTORY = 0x00000004;
    const uint FILE_READ_ATTRIBUTES = 0x00000080;
    const uint FILE_WRITE_ATTRIBUTES = 0x00000100;
    const uint DELETE = 0x00010000;
    const uint SYNCHRONIZE = 0x00100000;

    const uint SHARE_READ = 0x00000001;
    const uint SHARE_DELETE = 0x00000004;
    const uint SHARE_ALL = 0x00000007;

    const uint FILE_OPEN = 1;
    const uint FILE_CREATE = 2;

    const uint FILE_DIRECTORY_FILE = 0x00000001;
    const uint FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020;
    const uint FILE_NON_DIRECTORY_FILE = 0x00000040;
    const uint FILE_OPEN_REPARSE_POINT = 0x00200000;

    const uint FILE_ATTRIBUTE_DIRECTORY = 0x00000010;
    const uint FILE_ATTRIBUTE_DEVICE = 0x00000040;
    const uint FILE_ATTRIBUTE_NORMAL = 0x00000080;
    const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400;
    const uint UNSAFE_ATTRIBUTES = FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DEVICE;
    const uint OBJ_CASE_INSENSITIVE = 0x00000040;

    const int STATUS_NO_MORE_FILES = unchecked((int)0x80000006);
    const int STATUS_ACCESS_DENIED = unchecked((int)0xC0000022);
    const int STATUS_OBJECT_NAME_NOT_FOUND = unchecked((int)0xC0000034);
    const int STATUS_OBJECT_NAME_COLLISION = unchecked((int)0xC0000035);
    const int STATUS_OBJECT_PATH_NOT_FOUND = unchecked((int)0xC000003A);
    const int STATUS_SHARING_VIOLATION = unchecked((int)0xC0000043);
    const int STATUS_DELETE_PENDING = unchecked((int)0xC0000056);

    static readonly SecurityIdentifier CurrentUser = WindowsIdentity.GetCurrent().User;
    static readonly SecurityIdentifier SystemUser = new SecurityIdentifier("S-1-5-18");
    static readonly Regex ReservedName = new Regex(
        @"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9\u00b9\u00b2\u00b3]|LPT[1-9\u00b9\u00b2\u00b3]) *(\.|$)",
        RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);

    [StructLayout(LayoutKind.Sequential)]
    struct NtUnicode {
        public ushort Length;
        public ushort MaximumLength;
        public IntPtr Buffer;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct NtObjectAttributes {
        public int Length;
        public IntPtr RootDirectory;
        public IntPtr ObjectName;
        public uint Attributes;
        public IntPtr SecurityDescriptor;
        public IntPtr SecurityQualityOfService;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct NtIoStatus {
        public IntPtr Status;
        public IntPtr Information;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct ByHandleFileInformation {
        public uint Attributes;
        public uint CreatedLow, CreatedHigh, AccessLow, AccessHigh, ModifiedLow, ModifiedHigh;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }

    struct FileIdentity : IEquatable<FileIdentity> {
        public readonly uint Volume;
        public readonly uint IndexHigh;
        public readonly uint IndexLow;
        public readonly uint Attributes;

        public FileIdentity(ByHandleFileInformation info) {
            Volume = info.Volume;
            IndexHigh = info.IndexHigh;
            IndexLow = info.IndexLow;
            Attributes = info.Attributes;
        }

        public bool IsDirectory { get { return (Attributes & FILE_ATTRIBUTE_DIRECTORY) != 0; } }
        public bool IsReparseOrDevice { get { return (Attributes & UNSAFE_ATTRIBUTES) != 0; } }

        public bool Equals(FileIdentity other) {
            return Volume == other.Volume && IndexHigh == other.IndexHigh && IndexLow == other.IndexLow;
        }
        public override bool Equals(object obj) { return obj is FileIdentity && Equals((FileIdentity)obj); }
        public override int GetHashCode() {
            unchecked {
                int h = (int)Volume;
                h = (h * 397) ^ (int)IndexHigh;
                h = (h * 397) ^ (int)IndexLow;
                return h;
            }
        }
        public static bool operator ==(FileIdentity a, FileIdentity b) { return a.Equals(b); }
        public static bool operator !=(FileIdentity a, FileIdentity b) { return !a.Equals(b); }
    }

    sealed class BufferEntry {
        public string Name;
        public SafeFileHandle Handle;
        public FileIdentity Identity;
        public Dictionary<string, FileIdentity> Copies = new Dictionary<string, FileIdentity>(StringComparer.OrdinalIgnoreCase);
    }

    sealed class OwnedEntry {
        public SafeFileHandle Parent;
        public string Name;
        public SafeFileHandle Storage;
        public string Copy;
        public FileIdentity Expected;
    }

    [DllImport("ntdll.dll")]
    static extern int NtCreateFile(out SafeFileHandle file, uint access, ref NtObjectAttributes attributes,
        out NtIoStatus status, IntPtr allocation, uint fileAttributes, uint share, uint disposition,
        uint options, IntPtr ea, uint eaLength);

    [DllImport("ntdll.dll")]
    static extern int NtSetInformationFile(SafeFileHandle file, out NtIoStatus status, IntPtr info,
        int length, int informationClass);

    [DllImport("ntdll.dll")]
    static extern int NtQueryDirectoryFile(SafeFileHandle file, IntPtr eventHandle, IntPtr apcRoutine,
        IntPtr apcContext, out NtIoStatus status, byte[] buffer, uint length, int informationClass,
        [MarshalAs(UnmanagedType.U1)] bool returnSingleEntry, IntPtr fileName,
        [MarshalAs(UnmanagedType.U1)] bool restartScan);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateFileW(string path, uint access, uint share, IntPtr security,
        uint disposition, uint flags, IntPtr template);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandle(SafeFileHandle file, out ByHandleFileInformation info);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool FlushFileBuffers(SafeFileHandle file);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool ReadFile(SafeFileHandle file, byte[] buffer, uint toRead, out uint read, IntPtr overlapped);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool WriteFile(SafeFileHandle file, byte[] buffer, uint toWrite, out uint written, IntPtr overlapped);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetFileInformationByHandle(SafeFileHandle file, int infoClass, byte[] info, int size);

    static FileIdentity GetIdentity(SafeFileHandle handle) {
        ByHandleFileInformation info;
        if (!GetFileInformationByHandle(handle, out info)) throw new Win32Exception(Marshal.GetLastWin32Error());
        return new FileIdentity(info);
    }

    static bool IsNotFound(int status) {
        return status == STATUS_OBJECT_NAME_NOT_FOUND || status == STATUS_OBJECT_PATH_NOT_FOUND;
    }

    static bool IsTransientShare(int status) {
        return status == STATUS_SHARING_VIOLATION || status == STATUS_ACCESS_DENIED || status == STATUS_DELETE_PENDING;
    }

    static SafeFileHandle OpenAbsoluteDirectory(string path) {
        string root;
        string[] chain;
        ParseOutputDirectory(path, out root, out chain);
        var current = OpenRoot(root);
        try {
            foreach (string part in chain) {
                var next = OpenDirRel(current, part);
                current.Dispose();
                current = next;
            }
            return current;
        } catch {
            current.Dispose();
            throw;
        }
    }

    static SafeFileHandle OpenRoot(string path) {
        string openPath = path;
        if (openPath.StartsWith(@"\\?\") || openPath.StartsWith(@"\\.\")) {
            throw new IOException("Win32 device-namespace paths are not permitted.");
        }
        var handle = CreateFileW(openPath, FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES | SYNCHRONIZE,
            SHARE_ALL, IntPtr.Zero, 3, 0x02200000 /* BACKUP_SEMANTICS | OPEN_REPARSE_POINT */, IntPtr.Zero);
        if (handle.IsInvalid) {
            int err = Marshal.GetLastWin32Error();
            handle.Dispose();
            throw new Win32Exception(err, "Could not open directory: " + path);
        }
        try {
            var id = GetIdentity(handle);
            if (id.IsReparseOrDevice || !id.IsDirectory) {
                throw new IOException("Path is not a real non-reparse directory.");
            }
            return handle;
        } catch {
            handle.Dispose();
            throw;
        }
    }

    static int TryNtCreateRel(SafeFileHandle root, string name, uint access, uint fileAttributes, uint share,
        uint disposition, uint options, byte[] securityDescriptor, out SafeFileHandle handle) {
        handle = null;
        if (string.IsNullOrEmpty(name) || name.IndexOf('\\') >= 0 || name.IndexOf('/') >= 0 || name.IndexOf('\0') >= 0) {
            throw new IOException("Invalid relative object name.");
        }
        IntPtr nameBuffer = Marshal.StringToHGlobalUni(name);
        IntPtr unicodePtr = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(NtUnicode)));
        GCHandle secPin = default(GCHandle);
        try {
            var unicode = new NtUnicode {
                Length = (ushort)(name.Length * 2),
                MaximumLength = (ushort)(name.Length * 2 + 2),
                Buffer = nameBuffer
            };
            Marshal.StructureToPtr(unicode, unicodePtr, false);
            IntPtr sdPtr = IntPtr.Zero;
            if (securityDescriptor != null) {
                secPin = GCHandle.Alloc(securityDescriptor, GCHandleType.Pinned);
                sdPtr = secPin.AddrOfPinnedObject();
            }
            var attrs = new NtObjectAttributes {
                Length = Marshal.SizeOf(typeof(NtObjectAttributes)),
                RootDirectory = root.DangerousGetHandle(),
                ObjectName = unicodePtr,
                Attributes = OBJ_CASE_INSENSITIVE,
                SecurityDescriptor = sdPtr
            };
            NtIoStatus ios;
            int status = NtCreateFile(out handle, access, ref attrs, out ios, IntPtr.Zero,
                fileAttributes, share, disposition, options, IntPtr.Zero, 0);
            if (status < 0 && handle != null) {
                handle.Dispose();
                handle = null;
            }
            return status;
        } finally {
            if (secPin.IsAllocated) secPin.Free();
            Marshal.FreeHGlobal(unicodePtr);
            Marshal.FreeHGlobal(nameBuffer);
        }
    }

    static byte[] PrivateDirectorySecurityDescriptor() {
        var acl = new DirectorySecurity();
        acl.SetOwner(CurrentUser);
        acl.SetAccessRuleProtection(true, false);
        foreach (var sid in new[] { CurrentUser, SystemUser }) {
            acl.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl,
                InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit,
                PropagationFlags.None, AccessControlType.Allow));
        }
        return acl.GetSecurityDescriptorBinaryForm();
    }

    static byte[] PrivateFileSecurityDescriptor() {
        var acl = new FileSecurity();
        acl.SetOwner(CurrentUser);
        acl.SetAccessRuleProtection(true, false);
        foreach (var sid in new[] { CurrentUser, SystemUser }) {
            acl.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl,
                AccessControlType.Allow));
        }
        return acl.GetSecurityDescriptorBinaryForm();
    }

    static SafeFileHandle OpenDirRel(SafeFileHandle parent, string name) {
        SafeFileHandle handle;
        int status = TryNtCreateRel(parent, name,
            FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES | SYNCHRONIZE,
            0, SHARE_ALL, FILE_OPEN,
            FILE_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
            null, out handle);
        if (status < 0) {
            throw new IOException("Could not open directory entry '" + name + "' (0x" + status.ToString("X8") + ").");
        }
        try {
            var id = GetIdentity(handle);
            if (id.IsReparseOrDevice || !id.IsDirectory) {
                throw new IOException("Directory entry is a reparse point or not a directory.");
            }
            return handle;
        } catch {
            handle.Dispose();
            throw;
        }
    }

    static SafeFileHandle CreateOrOpenDirRel(SafeFileHandle parent, string name, bool allowExists, bool privateAcl) {
        SafeFileHandle created;
        int status = TryNtCreateRel(parent, name,
            FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES | SYNCHRONIZE,
            FILE_ATTRIBUTE_DIRECTORY, SHARE_ALL, FILE_CREATE,
            FILE_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
            privateAcl ? PrivateDirectorySecurityDescriptor() : null, out created);
        // Keep the handle returned by FILE_CREATE. Reopening the name could
        // adopt a substituted directory as our own staging tree.
        if (status >= 0) return created;
        if (allowExists && status == STATUS_OBJECT_NAME_COLLISION) return OpenDirRel(parent, name);
        throw new IOException("Could not create directory '" + name + "' (0x" + status.ToString("X8") + ").");
    }

    static FileIdentity? StatRel(SafeFileHandle parent, string name) {
        SafeFileHandle handle;
        int status = TryNtCreateRel(parent, name, FILE_READ_ATTRIBUTES | SYNCHRONIZE, 0,
            SHARE_ALL, FILE_OPEN, FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT, null, out handle);
        if (IsNotFound(status)) return null;
        if (status < 0) {
            throw new IOException("Could not stat entry '" + name + "' (0x" + status.ToString("X8") + ").");
        }
        using (handle) {
            return GetIdentity(handle);
        }
    }

    static bool ExistsRel(SafeFileHandle parent, string name) {
        return StatRel(parent, name).HasValue;
    }

    static int SetLinkOrRename(SafeFileHandle handle, int infoClass, SafeFileHandle targetDir, string targetName, bool replace) {
        byte[] encoded = Encoding.Unicode.GetBytes(targetName);
        int rootOffset = IntPtr.Size;
        int lenOffset = rootOffset + IntPtr.Size;
        int nameOffset = lenOffset + 4;
        int totalSize = nameOffset + encoded.Length;
        IntPtr info = Marshal.AllocHGlobal(totalSize);
        try {
            for (int i = 0; i < totalSize; ++i) Marshal.WriteByte(info, i, 0);
            Marshal.WriteByte(info, 0, (byte)(replace ? 1 : 0));
            Marshal.WriteIntPtr(info, rootOffset, targetDir.DangerousGetHandle());
            Marshal.WriteInt32(info, lenOffset, encoded.Length);
            Marshal.Copy(encoded, 0, new IntPtr(info.ToInt64() + nameOffset), encoded.Length);
            NtIoStatus ios;
            return NtSetInformationFile(handle, out ios, info, totalSize, infoClass);
        } finally {
            Marshal.FreeHGlobal(info);
        }
    }

    static void DeleteHandle(SafeFileHandle handle) {
        // Prefer POSIX delete semantics on Windows 10 1809+/11 so the entry
        // unlinks immediately upon handle close; fall back to standard disposition.
        byte[] posixFlags = BitConverter.GetBytes(0x00000003); // DELETE | POSIX_SEMANTICS
        if (SetFileInformationByHandle(handle, 21 /* FileDispositionInfoEx */, posixFlags, posixFlags.Length)) {
            return;
        }
        if (!SetFileInformationByHandle(handle, 4 /* FileDispositionInfo */, new byte[] { 1 }, 1)) {
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Could not mark handle for deletion.");
        }
    }

    static List<string> ListNames(SafeFileHandle directory) {
        var names = new List<string>();
        byte[] buffer = new byte[65536];
        bool restart = true;
        while (true) {
            NtIoStatus ios;
            int status = NtQueryDirectoryFile(directory, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero,
                out ios, buffer, (uint)buffer.Length, 12 /* FileNamesInformation */, false, IntPtr.Zero, restart);
            restart = false;
            if (status == STATUS_NO_MORE_FILES) break;
            if (status < 0) {
                throw new IOException("Could not enumerate directory handle (0x" + status.ToString("X8") + ").");
            }
            int offset = 0;
            while (true) {
                int nextOffset = BitConverter.ToInt32(buffer, offset);
                int nameLen = BitConverter.ToInt32(buffer, offset + 8);
                string entryName = Encoding.Unicode.GetString(buffer, offset + 12, nameLen);
                if (entryName != "." && entryName != "..") names.Add(entryName);
                if (nextOffset == 0) break;
                offset += nextOffset;
            }
        }
        return names;
    }

    static void RemoveChildrenNoFollow(SafeFileHandle directory, int depth) {
        if (depth > 64) throw new IOException("Render staging directory nesting exceeds safety limit.");
        foreach (string child in ListNames(directory)) {
            SafeFileHandle childHandle;
            int status = TryNtCreateRel(directory, child,
                FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES | DELETE | SYNCHRONIZE,
                0, SHARE_ALL, FILE_OPEN,
                FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
                null, out childHandle);
            if (IsNotFound(status)) continue;
            if (status < 0) {
                throw new IOException("Could not open staged entry '" + child + "' for cleanup (0x" + status.ToString("X8") + ").");
            }
            using (childHandle) {
                var id = GetIdentity(childHandle);
                if ((id.Attributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
                    // Never descend into a reparse point; delete only the link entry itself.
                    DeleteHandle(childHandle);
                } else if (id.IsDirectory) {
                    RemoveChildrenNoFollow(childHandle, depth + 1);
                    DeleteHandle(childHandle);
                } else {
                    DeleteHandle(childHandle);
                }
            }
        }
    }

    static byte[] ReadRegularFileRel(SafeFileHandle parent, string name, int maxBytes) {
        SafeFileHandle handle;
        int status = TryNtCreateRel(parent, name,
            FILE_READ_DATA | FILE_READ_ATTRIBUTES | SYNCHRONIZE,
            0, SHARE_ALL, FILE_OPEN,
            FILE_NON_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
            null, out handle);
        if (status < 0) {
            throw new IOException("Could not open regular file '" + name + "' (0x" + status.ToString("X8") + ").");
        }
        using (handle) {
            var id = GetIdentity(handle);
            if (id.IsReparseOrDevice || id.IsDirectory) {
                throw new IOException("File '" + name + "' is not a regular non-reparse file.");
            }
            using (var ms = new MemoryStream()) {
                byte[] buf = new byte[65536];
                while (true) {
                    uint got;
                    if (!ReadFile(handle, buf, (uint)buf.Length, out got, IntPtr.Zero)) {
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "Read failed for '" + name + "'.");
                    }
                    if (got == 0) break;
                    if (ms.Length + got > maxBytes) throw new IOException("File '" + name + "' exceeds bounded size.");
                    ms.Write(buf, 0, (int)got);
                }
                return ms.ToArray();
            }
        }
    }

    static void ValidateComponent(string part) {
        if (string.IsNullOrEmpty(part) || part == "." || part == "..") {
            throw new IOException("A render path contains an empty or traversal component.");
        }
        if (part.Length > 255 || part.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0 ||
            part.EndsWith(".") || part.EndsWith(" ")) {
            throw new IOException("A Windows render path component is unsafe.");
        }
        foreach (char c in part) {
            if (c < 0x20 || c == 0x7f) throw new IOException("A render path contains a control character.");
        }
        if (ReservedName.IsMatch(part)) {
            throw new IOException("A render path uses a reserved Windows device name.");
        }
    }

    static void ParseOutputDirectory(string raw, out string rootPath, out string[] chain) {
        if (string.IsNullOrEmpty(raw)) throw new IOException("Empty render output directory.");
        string normalized = raw.Replace('/', '\\');
        if (normalized.StartsWith(@"\\?\") || normalized.StartsWith(@"\\.\")) {
            throw new IOException("Win32 device-namespace paths are not permitted.");
        }
        string rest;
        if (normalized.Length >= 3 && char.IsLetter(normalized[0]) && normalized[1] == ':' && normalized[2] == '\\') {
            rootPath = normalized.Substring(0, 3).ToUpperInvariant();
            rest = normalized.Substring(3);
        } else if (normalized.StartsWith(@"\\")) {
            string trimmed = normalized.Substring(2);
            string[] uncParts = trimmed.Split(new[] { '\\' }, StringSplitOptions.RemoveEmptyEntries);
            if (uncParts.Length < 2) throw new IOException("Invalid UNC render output directory.");
            ValidateComponent(uncParts[0]);
            ValidateComponent(uncParts[1]);
            rootPath = @"\\" + uncParts[0] + @"\" + uncParts[1] + @"\";
            var tail = new List<string>();
            for (int i = 2; i < uncParts.Length; ++i) {
                ValidateComponent(uncParts[i]);
                tail.Add(uncParts[i]);
            }
            chain = tail.ToArray();
            return;
        } else {
            throw new IOException("Render directory must be an absolute DOS or UNC path.");
        }
        var parts = new List<string>();
        foreach (string part in rest.Split(new[] { '\\' }, StringSplitOptions.RemoveEmptyEntries)) {
            ValidateComponent(part);
            parts.Add(part);
        }
        chain = parts.ToArray();
    }

    static string[] ParseRelativePath(string raw) {
        if (string.IsNullOrEmpty(raw) || raw.IndexOf('\\') >= 0 || raw.StartsWith("/") || raw.EndsWith("/")) {
            throw new IOException("A render target relative path is unsafe.");
        }
        string[] parts = raw.Split('/');
        if (parts.Length == 0) throw new IOException("A render target relative path is empty.");
        foreach (string part in parts) ValidateComponent(part);
        return parts;
    }

    static string ChainKey(string[] parts, int count) {
        if (count == 0) return "";
        return string.Join("\0", parts, 0, count);
    }

    static Dictionary<string, object> DecodeJsonObject(byte[] bytes) {
        var js = new JavaScriptSerializer { MaxJsonLength = 16 * 1024 * 1024 };
        var obj = js.DeserializeObject(Encoding.UTF8.GetString(bytes)) as Dictionary<string, object>;
        if (obj == null) throw new IOException("Expected a JSON object.");
        return obj;
    }

    static string RequireString(Dictionary<string, object> map, string key) {
        object val;
        if (!map.TryGetValue(key, out val) || !(val is string)) {
            throw new IOException("Missing required string field '" + key + "'.");
        }
        return (string)val;
    }

    static long RequireInt64(Dictionary<string, object> map, string key) {
        object val;
        if (!map.TryGetValue(key, out val) || val == null) {
            throw new IOException("Missing required integer field '" + key + "'.");
        }
        if (val is int) return (int)val;
        if (val is long) return (long)val;
        if (val is decimal) {
            decimal d = (decimal)val;
            if (decimal.Truncate(d) != d) throw new IOException("Field '" + key + "' is not an integer.");
            return (long)d;
        }
        if (val is double) {
            double d = (double)val;
            if (Math.Truncate(d) != d || double.IsNaN(d) || double.IsInfinity(d)) {
                throw new IOException("Field '" + key + "' is not an integer.");
            }
            return (long)d;
        }
        throw new IOException("Field '" + key + "' is not an integer.");
    }

    static double RequireNumber(Dictionary<string, object> map, string key) {
        object val;
        if (!map.TryGetValue(key, out val) || val == null) {
            throw new IOException("Missing required numeric field '" + key + "'.");
        }
        return Convert.ToDouble(val, System.Globalization.CultureInfo.InvariantCulture);
    }

    static void WriteAll(SafeFileHandle handle, byte[] bytes, int count) {
        int offset = 0;
        while (offset < count) {
            byte[] slice = offset == 0 ? bytes : Slice(bytes, offset, count - offset);
            uint written;
            if (!WriteFile(handle, slice, (uint)(count - offset), out written, IntPtr.Zero) || written == 0) {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "WriteFile failed.");
            }
            offset += (int)written;
        }
    }

    static byte[] Slice(byte[] source, int offset, int length) {
        byte[] result = new byte[length];
        Buffer.BlockCopy(source, offset, result, 0, length);
        return result;
    }

    public static void Publish(string transactionPath) {
        PublishWithHook(transactionPath, null);
    }

    public static void PublishWithHook(string transactionPath, Action<string, string> hook) {
        var handles = new List<SafeFileHandle>();
        SafeFileHandle txHandle = null;
        string binding = "";
        try {
            txHandle = OpenAbsoluteDirectory(transactionPath);
            handles.Add(txHandle);
            var config = DecodeJsonObject(ReadRegularFileRel(txHandle, "request.json", 4 * 1024 * 1024));
            binding = RequireString(config, "binding");
            string token = RequireString(config, "token");
            Action<string, string> report = (statusState, statusDetail) => {
                string safeDetail = statusDetail ?? "";
                if (safeDetail.Length > 2048) safeDetail = safeDetail.Substring(0, 2048);
                byte[] payload = new UTF8Encoding(false).GetBytes(binding + statusState + "\n" + safeDetail);
                string tmpName = "status." + Guid.NewGuid().ToString("N") + ".tmp";
                SafeFileHandle tmp;
                int st = TryNtCreateRel(txHandle, tmpName,
                    FILE_WRITE_DATA | DELETE | FILE_READ_ATTRIBUTES | SYNCHRONIZE,
                    FILE_ATTRIBUTE_NORMAL, SHARE_READ, FILE_CREATE,
                    FILE_NON_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
                    null, out tmp);
                if (st < 0) throw new IOException("Could not create status temp file (0x" + st.ToString("X8") + ").");
                bool renamed = false;
                try {
                    WriteAll(tmp, payload, payload.Length);
                    FlushFileBuffers(tmp);
                    int lastStatus = 0;
                    for (int attempt = 0; attempt < 100; ++attempt) {
                        lastStatus = SetLinkOrRename(tmp, 10 /* FileRenameInformation */, txHandle, "status", true);
                        if (lastStatus >= 0) { renamed = true; break; }
                        if (!IsTransientShare(lastStatus)) break;
                        Thread.Sleep(10);
                    }
                    if (!renamed) {
                        throw new IOException("Could not publish render transaction status (0x" + lastStatus.ToString("X8") + ").");
                    }
                } finally {
                    if (!renamed) {
                        try { DeleteHandle(tmp); } catch {}
                    }
                    tmp.Dispose();
                }
            };

            string rootPath, journalParent, journalName;
            string[] rootChain;
            var relativeList = new List<string[]>();
            double deadlineUnix;
            try {
                if (!Regex.IsMatch(token, @"\Amcp-render-[0-9a-f]{32}\z")) throw new IOException("Invalid render token.");
                string directoryRaw = RequireString(config, "directory");
                string journalRaw = RequireString(config, "journal");
                deadlineUnix = RequireNumber(config, "deadline");

                object relObj;
                if (!config.TryGetValue("relative", out relObj) || !(relObj is IEnumerable) || relObj is string) {
                    throw new IOException("Missing relative target list.");
                }
                foreach (object item in (IEnumerable)relObj) {
                    string s = item as string;
                    if (s == null) throw new IOException("Invalid relative target entry.");
                    relativeList.Add(ParseRelativePath(s));
                }
                if (relativeList.Count == 0) throw new IOException("Empty render target list.");

                ParseOutputDirectory(directoryRaw, out rootPath, out rootChain);

                string journalPath = journalRaw.Replace('/', '\\');
                journalParent = Path.GetDirectoryName(journalPath);
                journalName = Path.GetFileName(journalPath);
                if (string.IsNullOrEmpty(journalParent) || string.IsNullOrEmpty(journalName)) {
                    throw new IOException("Invalid render job journal path.");
                }
                ValidateComponent(journalName);
            } catch (Exception invalid) {
                report("failed", invalid.Message);
                return;
            }

            double nowUnix = (DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds;
            double remaining = Math.Max(0.0, deadlineUnix - nowUnix);
            var clock = Stopwatch.StartNew();

            Action checkpoint = () => {
                if (hook != null) hook("checkpoint", "");
                if (ExistsRel(txHandle, "cancel") || clock.Elapsed.TotalSeconds >= remaining) {
                    throw new TimeoutException("Render publication was cancelled or reached its deadline.");
                }
            };

            bool committed = false;
            SafeFileHandle stageHandle = null;
            FileIdentity stageId = default(FileIdentity);
            var directories = new Dictionary<string, SafeFileHandle>(StringComparer.OrdinalIgnoreCase);
            var directoryIds = new Dictionary<string, FileIdentity>(StringComparer.OrdinalIgnoreCase);
            var buffers = new Dictionary<SafeFileHandle, BufferEntry>();
            var writers = new List<SafeFileHandle>();
            var owned = new List<OwnedEntry>();
            SafeFileHandle jobsHandle = null;
            FileIdentity jobsId = default(FileIdentity);

            Func<string[], bool, SafeFileHandle> locate = (dirChain, createMissing) => {
                SafeFileHandle curParent = directories[""];
                for (int depth = 1; depth <= dirChain.Length; ++depth) {
                    string compName = dirChain[depth - 1];
                    string key = ChainKey(dirChain, depth);
                    if (!directories.ContainsKey(key)) {
                        var opened = createMissing ? CreateOrOpenDirRel(curParent, compName, true, false)
                                                   : OpenDirRel(curParent, compName);
                        handles.Add(opened);
                        directories[key] = opened;
                        directoryIds[key] = GetIdentity(opened);
                    }
                    var expectedHandle = directories[key];
                    var expectedId = directoryIds[key];
                    var current = StatRel(curParent, compName);
                    if (!current.HasValue || current.Value.IsReparseOrDevice || !current.Value.IsDirectory ||
                        current.Value != expectedId) {
                        throw new IOException("A verified render output directory was replaced.");
                    }
                    curParent = expectedHandle;
                }
                return curParent;
            };

            Func<SafeFileHandle, BufferEntry> getBuffer = (bufParent) => {
                BufferEntry entry;
                if (!buffers.TryGetValue(bufParent, out entry)) {
                    string bufName = "." + token;
                    var dir = CreateOrOpenDirRel(bufParent, bufName, false, true);
                    handles.Add(dir);
                    entry = new BufferEntry { Name = bufName, Handle = dir, Identity = GetIdentity(dir) };
                    buffers[bufParent] = entry;
                }
                return entry;
            };

            Action<SafeFileHandle, string, FileIdentity> requireDirectory = (reqParent, reqName, reqExpected) => {
                var current = StatRel(reqParent, reqName);
                if (!current.HasValue || current.Value.IsReparseOrDevice || !current.Value.IsDirectory ||
                    current.Value != reqExpected) {
                    throw new IOException("A private render transaction directory was replaced.");
                }
            };

            Action<SafeFileHandle, BufferEntry> removeBuffer = (remParent, remBuf) => {
                requireDirectory(remParent, remBuf.Name, remBuf.Identity);
                foreach (var kv in remBuf.Copies) {
                    SafeFileHandle f;
                    int st = TryNtCreateRel(remBuf.Handle, kv.Key,
                        DELETE | FILE_READ_ATTRIBUTES | SYNCHRONIZE, 0, SHARE_ALL, FILE_OPEN,
                        FILE_NON_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
                        null, out f);
                    if (st < 0) throw new IOException("A private render copy is missing or inaccessible.");
                    using (f) {
                        var id = GetIdentity(f);
                        if (id.IsReparseOrDevice || id.IsDirectory || id != kv.Value) {
                            throw new IOException("A private render copy was replaced.");
                        }
                        DeleteHandle(f);
                    }
                }
                requireDirectory(remParent, remBuf.Name, remBuf.Identity);
                SafeFileHandle dirDel;
                int dst = TryNtCreateRel(remParent, remBuf.Name,
                    DELETE | FILE_READ_ATTRIBUTES | SYNCHRONIZE, 0, SHARE_ALL, FILE_OPEN,
                    FILE_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
                    null, out dirDel);
                if (dst < 0) throw new IOException("Could not open private render buffer for removal.");
                using (dirDel) {
                    var id = GetIdentity(dirDel);
                    if (id.IsReparseOrDevice || !id.IsDirectory || id != remBuf.Identity) {
                        throw new IOException("A private render transaction directory was replaced.");
                    }
                    DeleteHandle(dirDel);
                }
                remBuf.Handle.Dispose();
            };

            Action<OwnedEntry> rollbackEntry = item => {
                var observed = StatRel(item.Parent, item.Name);
                if (!observed.HasValue || observed.Value.IsReparseOrDevice ||
                    observed.Value.IsDirectory || observed.Value != item.Expected) return;
                if (StatRel(item.Storage, item.Copy) != item.Expected) {
                    throw new IOException("Private rollback copy was replaced.");
                }
                if (hook != null) hook("before_rollback_rename", item.Name);
                // Deny competing renames between identity check and quarantine.
                SafeFileHandle entry;
                int st = TryNtCreateRel(item.Parent, item.Name,
                    DELETE | FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES | SYNCHRONIZE,
                    0, SHARE_READ, FILE_OPEN,
                    FILE_NON_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
                    null, out entry);
                if (IsNotFound(st)) return;
                if (st < 0) {
                    throw new IOException("Could not open published entry during rollback (0x" + st.ToString("X8") + ").");
                }
                using (entry) {
                    var currentId = GetIdentity(entry);
                    if (currentId.IsReparseOrDevice || currentId.IsDirectory || currentId != item.Expected) {
                        return;
                    }
                    string held = item.Copy + ".rollback";
                    int rst = SetLinkOrRename(entry, 10 /* FileRenameInformation */, item.Storage, held, false);
                    if (rst < 0) {
                        throw new IOException("Could not quarantine published output during rollback (0x" + rst.ToString("X8") + ").");
                    }
                    DeleteHandle(entry);
                }
            };

            string outcome = "failed";
            string detail = "";
            try {
                jobsHandle = OpenAbsoluteDirectory(journalParent);
                handles.Add(jobsHandle);
                jobsId = GetIdentity(jobsHandle);

                var rootHandle = OpenRoot(rootPath);
                handles.Add(rootHandle);
                directories[""] = rootHandle;
                directoryIds[""] = GetIdentity(rootHandle);

                foreach (string[] rel in relativeList) {
                    checkpoint();
                    string[] parentChain = new string[rootChain.Length + rel.Length - 1];
                    Array.Copy(rootChain, 0, parentChain, 0, rootChain.Length);
                    if (rel.Length > 1) Array.Copy(rel, 0, parentChain, rootChain.Length, rel.Length - 1);
                    var parent = locate(parentChain, true);
                    if (ExistsRel(parent, rel[rel.Length - 1])) {
                        throw new IOException("Render target already exists.");
                    }
                }

                stageHandle = CreateOrOpenDirRel(txHandle, "audio", false, true);
                handles.Add(stageHandle);
                stageId = GetIdentity(stageHandle);

                foreach (string[] rel in relativeList) {
                    SafeFileHandle cur = stageHandle;
                    var openedTemp = new List<SafeFileHandle>();
                    try {
                        for (int i = 0; i < rel.Length - 1; ++i) {
                            var next = CreateOrOpenDirRel(cur, rel[i], true, true);
                            openedTemp.Add(next);
                            cur = next;
                        }
                    } finally {
                        foreach (var h in openedTemp) h.Dispose();
                    }
                }

                requireDirectory(txHandle, "audio", stageId);
                report("ready", "");
                while (!ExistsRel(txHandle, "go")) {
                    checkpoint();
                    Thread.Sleep(25);
                }

                checkpoint();
                requireDirectory(txHandle, "audio", stageId);
                byte[] candidateBytes = ReadRegularFileRel(txHandle, "candidate.json", 8 * 1024 * 1024);
                var record = DecodeJsonObject(candidateBytes);
                if (RequireString(record, "render_transaction") != token || RequireString(record, "state") != "completed") {
                    throw new IOException("The prepared render job identity did not match.");
                }
                object filesObj;
                if (!record.TryGetValue("render_files", out filesObj) || !(filesObj is IEnumerable) || filesObj is string) {
                    throw new IOException("The prepared render result did not describe every output.");
                }
                var filesList = new List<Dictionary<string, object>>();
                foreach (object item in (IEnumerable)filesObj) {
                    var row = item as Dictionary<string, object>;
                    if (row == null) throw new IOException("Invalid render file descriptor.");
                    filesList.Add(row);
                }
                if (filesList.Count != relativeList.Count) {
                    throw new IOException("The prepared render result did not describe every output.");
                }

                for (int index = 0; index < relativeList.Count; ++index) {
                    checkpoint();
                    string[] rel = relativeList[index];
                    var meta = filesList[index];
                    long expectedBytes = RequireInt64(meta, "bytes");
                    string expectedSha = RequireString(meta, "sha256").ToLowerInvariant();
                    string[] parentChain = new string[rootChain.Length + rel.Length - 1];
                    Array.Copy(rootChain, 0, parentChain, 0, rootChain.Length);
                    if (rel.Length > 1) Array.Copy(rel, 0, parentChain, rootChain.Length, rel.Length - 1);
                    var parent = locate(parentChain, false);
                    string name = rel[rel.Length - 1];
                    string copyName = index.ToString(System.Globalization.CultureInfo.InvariantCulture);
                    var storage = getBuffer(parent);

                    var sourceDirs = new List<SafeFileHandle>();
                    SafeFileHandle sourceDir = stageHandle;
                    try {
                        for (int i = 0; i < rel.Length - 1; ++i) {
                            var sub = OpenDirRel(sourceDir, rel[i]);
                            sourceDirs.Add(sub);
                            sourceDir = sub;
                        }
                        SafeFileHandle source;
                        int sst = TryNtCreateRel(sourceDir, name,
                            FILE_READ_DATA | FILE_READ_ATTRIBUTES | SYNCHRONIZE,
                            0, SHARE_READ, FILE_OPEN,
                            FILE_NON_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
                            null, out source);
                        if (sst < 0) {
                            throw new IOException("Could not open staged output '" + name + "' (0x" + sst.ToString("X8") + ").");
                        }
                        using (source) {
                            var srcId = GetIdentity(source);
                            if (srcId.IsReparseOrDevice || srcId.IsDirectory) {
                                throw new IOException("The staged render is not a regular file.");
                            }
                            SafeFileHandle target;
                            int tst = TryNtCreateRel(storage.Handle, copyName,
                                FILE_WRITE_DATA | FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES | DELETE | SYNCHRONIZE,
                                FILE_ATTRIBUTE_NORMAL, SHARE_READ | SHARE_DELETE, FILE_CREATE,
                                FILE_NON_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
                                PrivateFileSecurityDescriptor(), out target);
                            if (tst < 0) {
                                throw new IOException("Could not create private render copy (0x" + tst.ToString("X8") + ").");
                            }
                            FileIdentity copyId;
                            // Keep the file ID live and prevent in-place changes through
                            // either link until publication settles.
                            handles.Add(target);
                            writers.Add(target);
                            {
                                copyId = GetIdentity(target);
                                storage.Copies[copyName] = copyId;
                                long size = 0;
                                string actualSha;
                                using (var sha = SHA256.Create()) {
                                    byte[] chunk = new byte[1024 * 1024];
                                    while (true) {
                                        uint got;
                                        if (!ReadFile(source, chunk, (uint)chunk.Length, out got, IntPtr.Zero)) {
                                            throw new Win32Exception(Marshal.GetLastWin32Error(), "Failed reading staged render.");
                                        }
                                        if (got == 0) break;
                                        checkpoint();
                                        WriteAll(target, chunk, (int)got);
                                        sha.TransformBlock(chunk, 0, (int)got, null, 0);
                                        size += got;
                                    }
                                    sha.TransformFinalBlock(new byte[0], 0, 0);
                                    actualSha = BitConverter.ToString(sha.Hash).Replace("-", "").ToLowerInvariant();
                                }
                                if (!FlushFileBuffers(target)) {
                                    throw new Win32Exception(Marshal.GetLastWin32Error(), "Could not flush private render copy.");
                                }
                                if (size != expectedBytes || actualSha != expectedSha) {
                                    throw new IOException("A staged output changed after verification.");
                                }
                                checkpoint();
                                locate(parentChain, false);
                                if (hook != null) hook("before_link", name);
                                int lst = SetLinkOrRename(target, 11 /* FileLinkInformation */, parent, name, false);
                                if (lst < 0) {
                                    if (lst == STATUS_OBJECT_NAME_COLLISION) {
                                        throw new IOException("Render target already exists.");
                                    }
                                    throw new IOException("Could not publish render hard link (0x" + lst.ToString("X8") + ").");
                                }
                            }
                            owned.Add(new OwnedEntry {
                                Parent = parent, Name = name, Storage = storage.Handle,
                                Copy = copyName, Expected = copyId
                            });
                            if (hook != null) hook("after_link", name);
                        }
                    } finally {
                        foreach (var h in sourceDirs) h.Dispose();
                    }
                }

                // Sharing violations can delay the rename for seconds. Recheck
                // authorization and output identities on every attempt.
                Action validateCommit = () => {
                    for (int index = 0; index < relativeList.Count; ++index) {
                        checkpoint();
                        string[] rel = relativeList[index];
                        var item = owned[index];
                        string[] parentChain = new string[rootChain.Length + rel.Length - 1];
                        Array.Copy(rootChain, 0, parentChain, 0, rootChain.Length);
                        if (rel.Length > 1) Array.Copy(rel, 0, parentChain, rootChain.Length, rel.Length - 1);
                        locate(parentChain, false);
                        var pubId = StatRel(item.Parent, item.Name);
                        var copyId = StatRel(item.Storage, item.Copy);
                        requireDirectory(item.Parent, buffers[item.Parent].Name, buffers[item.Parent].Identity);
                        if (!pubId.HasValue || !copyId.HasValue || pubId.Value.IsReparseOrDevice ||
                            pubId.Value.IsDirectory || pubId.Value != item.Expected || copyId.Value != item.Expected) {
                            throw new IOException("A published output was replaced before the result was committed.");
                        }
                    }

                    checkpoint();
                    using (var checkJobs = OpenAbsoluteDirectory(journalParent)) {
                        if (GetIdentity(checkJobs) != jobsId) {
                            throw new IOException("The render job journal directory was replaced.");
                        }
                    }
                    var activeRecord = DecodeJsonObject(ReadRegularFileRel(jobsHandle, journalName, 8 * 1024 * 1024));
                    string activeState = RequireString(activeRecord, "state");
                    if (activeState != "running") {
                        throw new IOException("The active job journal does not authorize this publication.");
                    }
                    foreach (string field in new[] { "render_transaction", "job_id", "session_id", "instance_id", "project_id" }) {
                        if (RequireString(activeRecord, field) != RequireString(record, field)) {
                            throw new IOException("The active job journal does not authorize this publication.");
                        }
                    }

                    checkpoint();
                };
                string commitTemp = "candidate." + Guid.NewGuid().ToString("N") + ".tmp";
                SafeFileHandle candidateHandle;
                int cst = TryNtCreateRel(txHandle, commitTemp,
                    FILE_WRITE_DATA | DELETE | FILE_READ_ATTRIBUTES | SYNCHRONIZE,
                    FILE_ATTRIBUTE_NORMAL, SHARE_READ, FILE_CREATE,
                    FILE_NON_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
                    PrivateFileSecurityDescriptor(), out candidateHandle);
                if (cst < 0) {
                    throw new IOException("Could not create private commit journal (0x" + cst.ToString("X8") + ").");
                }
                bool commitRenamed = false;
                try {
                    WriteAll(candidateHandle, candidateBytes, candidateBytes.Length);
                    if (!FlushFileBuffers(candidateHandle)) {
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "Could not flush commit journal.");
                    }
                    int commitStatus = 0;
                    for (int attempt = 0; attempt < 100; ++attempt) {
                        if (hook != null) hook("before_commit", attempt.ToString());
                        validateCommit();
                        commitStatus = SetLinkOrRename(candidateHandle, 10 /* FileRenameInformation */, jobsHandle, journalName, true);
                        if (commitStatus >= 0) { commitRenamed = true; break; }
                        if (!IsTransientShare(commitStatus)) break;
                        Thread.Sleep(25);
                    }
                    if (!commitRenamed) {
                        throw new IOException("Could not commit the render job journal (0x" + commitStatus.ToString("X8") + ").");
                    }
                } finally {
                    if (!commitRenamed) {
                        try { DeleteHandle(candidateHandle); } catch {}
                    }
                    candidateHandle.Dispose();
                }
                committed = true;
                outcome = "committed";
                detail = "";
            } catch (Exception failure) {
                outcome = committed ? "uncertain" : "failed";
                detail = failure.Message;
            } finally {
                foreach (var writer in writers) writer.Dispose();
            }

            if (!committed) {
                // A locked output must not strand unrelated, removable links.
                for (int i = owned.Count - 1; i >= 0; --i) {
                    try {
                        rollbackEntry(owned[i]);
                    } catch (Exception rollbackFailure) {
                        if (outcome != "uncertain") detail += "; rollback could not be proven: " + rollbackFailure.Message;
                        outcome = "uncertain";
                    }
                }
            }
            if (outcome != "uncertain") {
                try {
                    foreach (var kv in buffers) {
                        removeBuffer(kv.Key, kv.Value);
                    }
                    if (stageHandle != null) {
                        var cleanupClock = Stopwatch.StartNew();
                        while (ExistsRel(txHandle, "renderer") && !ExistsRel(txHandle, "release")) {
                            if (cleanupClock.Elapsed.TotalSeconds >= 5.0) {
                                throw new TimeoutException("The renderer did not release its staging tree.");
                            }
                            Thread.Sleep(25);
                        }
                        requireDirectory(txHandle, "audio", stageId);
                        RemoveChildrenNoFollow(stageHandle, 0);
                        SafeFileHandle stageDel;
                        int sst = TryNtCreateRel(txHandle, "audio",
                            DELETE | FILE_READ_ATTRIBUTES | SYNCHRONIZE, 0, SHARE_ALL, FILE_OPEN,
                            FILE_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT | FILE_OPEN_REPARSE_POINT,
                            null, out stageDel);
                        if (sst < 0) throw new IOException("Could not open audio staging directory for removal.");
                        using (stageDel) {
                            var curId = GetIdentity(stageDel);
                            if (curId.IsReparseOrDevice || !curId.IsDirectory || curId != stageId) {
                                throw new IOException("A private render transaction directory was replaced.");
                            }
                            DeleteHandle(stageDel);
                        }
                        stageHandle.Dispose();
                    }
                } catch (Exception failure) {
                    outcome = "uncertain";
                    detail = "Private render staging retained: " + failure.Message;
                }
            }
            report(outcome, detail);
        } finally {
            foreach (var h in handles) {
                try { if (h != null && !h.IsClosed) h.Dispose(); } catch {}
            }
        }
    }
}
'@
if ($MyInvocation.InvocationName -ne '.') {
    try {
        [McpWindowsRenderPublisher]::Publish($Transaction)
    } catch {
        # A failed transaction open may indicate a substituted ancestor.
        # Never reopen it by path to append diagnostics.
        [Console]::Error.WriteLine($_.ToString())
        exit 1
    }
}
]=]
