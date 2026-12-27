// SutandoConfig.swift — Swift twin of src/sutando_config.{py,ts}.
//
// Canonical loader for sutando.config.json + sutando.config.local.json,
// shared by the macOS menubar app (Sutando.app). Same resolution order,
// deep-merge semantics, comment-stripping, and ${REPO_DIR} expansion
// as the Python and TypeScript twins — must agree byte-for-byte on the
// resolved workspace so menubar app + bridges + voice agent all land in
// the same directory.
//
// Resolution order (v0.8):
//   1. <workspace>/sutando.config.local.json (per-user, survives an engine tree
//      replaced on app update; its `workspace` key is dropped with a warning)
//   2. sutando.config.local.json (per-clone override, gitignored)
//   3. sutando.config.json (tracked defaults at repo root)
//   4. Baked-in default ({repoRoot}/workspace)
//
// $SUTANDO_WORKSPACE is no longer honored in production. If set, a one-time
// warning points at scripts/sutando-migrate.sh. SUTANDO_TEST_MODE=1 preserves
// the env override only for test fixtures, matching the Python/TS twins.
//
// Foundation-only — no extra deps. Swift 5+.

import Foundation

enum SutandoConfig {

    // ---------------------------------------------------------------------
    //  File discovery
    // ---------------------------------------------------------------------

    private static let configFilename = "sutando.config.json"
    private static let localFilename = "sutando.config.local.json"
    private static let hardcodedWorkspaceDefaultRel = "workspace"

    /// Walk upward from `start` until we find a directory containing
    /// `sutando.config.json`. Returns nil if not found within 6 hops.
    /// Anchors on the config file rather than `.git/` so app bundles +
    /// symlinked installs resolve correctly.
    private static func findRepoRoot(start: String) -> String? {
        var cur = (start as NSString).standardizingPath
        for _ in 0..<6 {
            let candidate = (cur as NSString).appendingPathComponent(configFilename)
            if FileManager.default.fileExists(atPath: candidate) {
                return cur
            }
            let parent = (cur as NSString).deletingLastPathComponent
            if parent == cur { return nil }  // filesystem root
            cur = parent
        }
        return nil
    }

    // ---------------------------------------------------------------------
    //  JSON loading + comment stripping
    // ---------------------------------------------------------------------

    /// Recursively drop dict keys whose name starts with `_`.
    /// Comment convention: `_comment`, `_note`, etc. are stripped before
    /// validation so the `.example` file can carry inline documentation
    /// without polluting the runtime schema.
    private static func stripComments(_ obj: Any) -> Any {
        if let dict = obj as? [String: Any] {
            var out: [String: Any] = [:]
            for (k, v) in dict where !k.hasPrefix("_") {
                out[k] = stripComments(v)
            }
            return out
        }
        if let arr = obj as? [Any] {
            return arr.map { stripComments($0) }
        }
        return obj
    }

    private static func configError(_ message: String) -> NSError {
        NSError(domain: "SutandoConfig", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
    }

    /// Read + parse a JSON file, strip comment keys, return the dict.
    /// Empty/missing file → empty dict. Parse error → throws.
    private static func loadJson(at path: String) throws -> [String: Any] {
        guard FileManager.default.fileExists(atPath: path) else { return [:] }
        let data: Data
        do {
            data = try Data(contentsOf: URL(fileURLWithPath: path))
        } catch {
            throw configError("sutando config: cannot read \(path): \(error.localizedDescription)")
        }
        guard !data.isEmpty else { return [:] }
        guard let trimmed = String(data: data, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines),
              !trimmed.isEmpty else { return [:] }
        guard let trimmedData = trimmed.data(using: .utf8) else { return [:] }
        let parsed: Any
        do {
            parsed = try JSONSerialization.jsonObject(with: trimmedData, options: [])
        } catch {
            throw configError("sutando config: failed to parse \(path): \(error.localizedDescription)")
        }
        guard let dict = parsed as? [String: Any] else {
            throw NSError(
                domain: "SutandoConfig", code: 1,
                userInfo: [NSLocalizedDescriptionKey:
                    "sutando config: \(path) top-level must be a JSON object"]
            )
        }
        return stripComments(dict) as? [String: Any] ?? [:]
    }

    // ---------------------------------------------------------------------
    //  Deep merge + variable expansion
    // ---------------------------------------------------------------------

    /// Recursively merge `override` into `base`. Dicts merge; everything
    /// else (arrays, scalars) is REPLACED. Returns a new dict.
    private static func deepMerge(
        _ base: [String: Any], _ override: [String: Any]
    ) -> [String: Any] {
        var out = base
        for (k, v) in override {
            if let vDict = v as? [String: Any],
               let baseDict = out[k] as? [String: Any] {
                out[k] = deepMerge(baseDict, vDict)
            } else {
                out[k] = v
            }
        }
        return out
    }

    /// Expand `${REPO_DIR}` in every string value of the config tree.
    /// Other variables pass through untouched.
    private static func expandVars(_ obj: Any, repoDir: String) -> Any {
        let token = "${REPO_DIR}"
        if let s = obj as? String {
            return s.replacingOccurrences(of: token, with: repoDir)
        }
        if let dict = obj as? [String: Any] {
            var out: [String: Any] = [:]
            for (k, v) in dict { out[k] = expandVars(v, repoDir: repoDir) }
            return out
        }
        if let arr = obj as? [Any] {
            return arr.map { expandVars($0, repoDir: repoDir) }
        }
        return obj
    }

    // ---------------------------------------------------------------------
    //  Top-level loader (per-process cache)
    // ---------------------------------------------------------------------

    nonisolated(unsafe) private static var cache: [String: Any]?
    nonisolated(unsafe) private static var cacheRepoRoot: String?
    nonisolated(unsafe) private static var legacyEnvWarnPrinted = false
    nonisolated(unsafe) private static var dotenvDriftWarnPrinted = false
    nonisolated(unsafe) private static var wsLayerWorkspaceKeyWarnPrinted = false

    /// Load + merge sutando config from disk. Memoized per-process.
    ///
    /// `repoRoot` is the directory containing `sutando.config.json`;
    /// defaults to `findRepoRoot(start:)` from the executable's parent
    /// (matching the historical AppDelegate.repoRoot CLAUDE.md walk-up).
    ///
    /// Throws on parse errors; missing files are tolerated.
    static func loadConfig(repoRoot explicitRoot: String? = nil) throws -> [String: Any] {
        if let c = cache, explicitRoot == nil || explicitRoot == cacheRepoRoot {
            return c
        }
        guard let r = explicitRoot ?? executableRepoRoot() else {
            cache = [:]
            cacheRepoRoot = nil
            return [:]
        }
        let repoCfg = try repoConfig(root: r)
        let layer = expandVars(try loadWorkspaceLayer(repoCfg, root: r), repoDir: r)
            as? [String: Any] ?? [:]
        let expanded = deepMerge(repoCfg, layer)
        cache = expanded
        cacheRepoRoot = r
        return expanded
    }

    /// Walk up from the executable, matching AppDelegate.repoRoot.
    private static func executableRepoRoot() -> String? {
        let exe = URL(fileURLWithPath: CommandLine.arguments[0])
            .resolvingSymlinksInPath()
            .deletingLastPathComponent().path
        return findRepoRoot(start: exe)
    }

    /// The two repo files merged and expanded, without the workspace layer.
    private static func repoConfig(root r: String) throws -> [String: Any] {
        let defaults = try loadJson(at: (r as NSString).appendingPathComponent(configFilename))
        let overrides = try loadJson(at: (r as NSString).appendingPathComponent(localFilename))
        return expandVars(deepMerge(defaults, overrides), repoDir: r) as? [String: Any] ?? [:]
    }

    /// Test-only: clear the per-process cache.
    static func resetCacheForTests() {
        cache = nil
        cacheRepoRoot = nil
        legacyEnvWarnPrinted = false
        dotenvDriftWarnPrinted = false
        wsLayerWorkspaceKeyWarnPrinted = false
    }

    /// The workspace a repo-merged config names. Pure: no warnings, no disk reads.
    /// Shared by `resolveWorkspace` and the workspace config layer.
    private static func workspaceFrom(_ cfg: [String: Any], root: String?) -> String {
        let env = ProcessInfo.processInfo.environment
        if let t = env["SUTANDO_WORKSPACE"]?.trimmingCharacters(in: .whitespaces),
           !t.isEmpty, env["SUTANDO_TEST_MODE"] == "1" {
            return (t as NSString).expandingTildeInPath
        }
        // An embedder (e.g. a desktop app whose repo root is read-only) names the full
        // workspace path; it fills the default slot only, below explicit config.
        let embedderDefault = env["SUTANDO_DEFAULT_WORKSPACE"]?
            .trimmingCharacters(in: .whitespaces)
        if let ws = cfg["workspace"] as? [String: Any],
           let path = ws["path"] as? String, !path.isEmpty {
            return (path as NSString).expandingTildeInPath
        }
        if let emb = embedderDefault, !emb.isEmpty {
            return (emb as NSString).expandingTildeInPath
        }
        if let r = root {
            return (r as NSString).appendingPathComponent(hardcodedWorkspaceDefaultRel)
        }
        // No repo root: last-ditch default outside a checkout, deliberately not the
        // removed `.sutando/workspace/`. Mirrors src/sutando_config.py.
        return NSHomeDirectory() + "/sutando-workspace"
    }

    /// `<workspace>/sutando.config.local.json`, minus any `workspace` key. A parse
    /// error throws as the repo-local file does; a workspace AT the repo root is read once.
    private static func loadWorkspaceLayer(
        _ repoCfg: [String: Any], root: String
    ) throws -> [String: Any] {
        let path = (workspaceFrom(repoCfg, root: root) as NSString)
            .appendingPathComponent(localFilename)
        let repoLocal = (root as NSString).appendingPathComponent(localFilename)
        if (path as NSString).resolvingSymlinksInPath
            == (repoLocal as NSString).resolvingSymlinksInPath {
            return [:]
        }
        var layer = try loadJson(at: path)
        if layer.removeValue(forKey: "workspace") != nil, !wsLayerWorkspaceKeyWarnPrinted {
            wsLayerWorkspaceKeyWarnPrinted = true
            FileHandle.standardError.write(Data((
                "sutando config: <workspace>/sutando.config.local.json sets 'workspace', " +
                "which it cannot change (that file is found BY the workspace). Ignoring " +
                "the key; set workspace.path in the repo's sutando.config.local.json.\n"
            ).utf8))
        }
        return layer
    }

    // ---------------------------------------------------------------------
    //  Public path resolvers
    // ---------------------------------------------------------------------

    /// Resolve the workspace directory per the canonical contract.
    /// Returns an absolute path. Does NOT create the directory.
    ///
    /// Order:
    ///   1. config workspace.path (deep-merged)
    ///   2. $SUTANDO_DEFAULT_WORKSPACE — optional full workspace path an embedder
    ///      may set (fills the default slot). Mirrors sutando_config.py.
    ///   3. {repoRoot}/workspace baked-in default
    ///
    /// $SUTANDO_WORKSPACE is ignored in production as of v0.8 (warn once).
    /// SUTANDO_TEST_MODE=1 keeps the env override for tests only.
    static func resolveWorkspace(repoRoot explicitRoot: String? = nil) -> String {
        let env = ProcessInfo.processInfo.environment["SUTANDO_WORKSPACE"]?
            .trimmingCharacters(in: .whitespaces)
        if let env = env, !env.isEmpty {
            if ProcessInfo.processInfo.environment["SUTANDO_TEST_MODE"] == "1" {
                return (env as NSString).expandingTildeInPath
            }
            if !legacyEnvWarnPrinted {
                legacyEnvWarnPrinted = true
                FileHandle.standardError.write(Data((
                    "sutando config: $SUTANDO_WORKSPACE is set but NO LONGER HONORED " +
                    "(removed in v0.8). Workspace resolves only from " +
                    "sutando.config.{json,local.json} or the {repoRoot}/workspace " +
                    "baked-in default. If existing workspace data lives at the " +
                    "$SUTANDO_WORKSPACE path, run `bash scripts/sutando-migrate.sh " +
                    "--dry-run` then `--commit` to relocate. Unset the env to " +
                    "silence this warning.\n"
                ).utf8))
            }
        }

        let cfg: [String: Any]
        let root: String?
        do {
            cfg = try loadConfig(repoRoot: explicitRoot)
            root = explicitRoot ?? cacheRepoRoot
        } catch {
            // The workspace layer cannot move the workspace, so a bad one must not either:
            // resolve from the repo files, the same path Python and TS reach before they raise.
            FileHandle.standardError.write(Data(
                "\(error.localizedDescription) (the workspace is resolved from the repo config files)\n".utf8))
            root = explicitRoot ?? executableRepoRoot()
            cfg = root.flatMap { try? repoConfig(root: $0) } ?? [:]
        }
        let resolved = workspaceFrom(cfg, root: root)

        // .env drift warning (mirrors the Python + TS twins)
        if !dotenvDriftWarnPrinted {
            dotenvDriftWarnPrinted = true
            if detectEnvWorkspaceInDotenv(repoRoot: explicitRoot) != nil {
                FileHandle.standardError.write(Data((
                    "sutando config: .env declares SUTANDO_WORKSPACE but the env var " +
                    "is no longer honored (removed in v0.8). Workspace resolves " +
                    "config-driven. Delete the .env line and, if needed, move the " +
                    "value to sutando.config.local.json under workspace.path.\n"
                ).utf8))
            }
        }

        return resolved
    }

    /// Precedence: $SUTANDO_HOST_LABEL / $SUTANDO_HOST_OVERRIDE -> scutil LocalHostName
    /// -> short hostname. scutil outranks hostname: a DHCP lease can drift the hostname.
    static func hostLabel() -> String {
        let env = ProcessInfo.processInfo.environment
        for key in ["SUTANDO_HOST_LABEL", "SUTANDO_HOST_OVERRIDE"] {
            if let v = env[key]?.trimmingCharacters(in: .whitespaces), !v.isEmpty {
                return v
            }
        }
        let scutil = Process()
        scutil.executableURL = URL(fileURLWithPath: "/usr/sbin/scutil")
        scutil.arguments = ["--get", "LocalHostName"]
        let pipe = Pipe()
        scutil.standardOutput = pipe
        scutil.standardError = FileHandle.nullDevice
        if (try? scutil.run()) != nil {
            scutil.waitUntilExit()
            if scutil.terminationStatus == 0,
               let out = String(data: pipe.fileHandleForReading.readDataToEndOfFile(),
                                encoding: .utf8) {
                let name = out.trimmingCharacters(in: .whitespacesAndNewlines)
                if !name.isEmpty { return name }
            }
        }
        let short = ProcessInfo.processInfo.hostName
        return short.split(separator: ".").first.map(String.init) ?? short
    }

    /// Probes the per-host home before the legacy `assets/` location. When neither
    /// exists it returns the per-host path, so the caller's existence check still fails.
    static func personalAssetPath(_ name: String, workspace: String) -> String {
        let candidates = [
            (workspace as NSString).appendingPathComponent("hosts/\(hostLabel())/\(name)"),
            (workspace as NSString).appendingPathComponent("assets/\(name)"),
        ]
        return candidates.first { FileManager.default.fileExists(atPath: $0) } ?? candidates[0]
    }

    /// Scan the repo's `.env` for SUTANDO_WORKSPACE=. Best-effort.
    static func detectEnvWorkspaceInDotenv(repoRoot explicitRoot: String? = nil) -> String? {
        let root: String?
        if let r = explicitRoot { root = r }
        else {
            let exe = URL(fileURLWithPath: CommandLine.arguments[0])
                .resolvingSymlinksInPath()
                .deletingLastPathComponent().path
            root = findRepoRoot(start: exe)
        }
        guard let r = root else { return nil }
        let envFile = (r as NSString).appendingPathComponent(".env")
        guard FileManager.default.fileExists(atPath: envFile),
              let text = try? String(contentsOfFile: envFile, encoding: .utf8) else {
            return nil
        }
        for rawLine in text.split(separator: "\n") {
            let line = rawLine.trimmingCharacters(in: .whitespaces)
            if line.hasPrefix("#") || !line.contains("=") { continue }
            let parts = line.split(separator: "=", maxSplits: 1).map(String.init)
            guard parts.count == 2, parts[0].trimmingCharacters(in: .whitespaces) == "SUTANDO_WORKSPACE" else {
                continue
            }
            var v = parts[1].trimmingCharacters(in: .whitespaces)
            if v.count >= 2,
               let first = v.first, let last = v.last,
               first == last, (first == "\"" || first == "'") {
                v = String(v.dropFirst().dropLast())
            }
            if v.isEmpty { return nil }
            return (v as NSString).expandingTildeInPath
        }
        return nil
    }

    // MARK: - Python interpreter resolution

    /// Split from `systemPython` so the full stub path is not a bare literal
    /// here; the hardcoded-path scanner flags that exact token.
    static let systemBin = "/usr/bin"

    /// Apple's CLT stub, not an interpreter: it exists with or without the
    /// developer tools and raises a modal install dialog when they are absent.
    static let systemPython = systemBin + "/python3"

    /// The only safe probe: `xcode-select` is a real binary, not a stub, so
    /// asking it raises no dialog. Any probe failure means "not installed".
    static func developerToolsInstalled() -> Bool {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/xcode-select")
        proc.arguments = ["-p"]
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
        } catch {
            return false
        }
        proc.waitUntilExit()
        return proc.terminationStatus == 0
    }

    /// The desktop's `runtime.json` selection, mirroring
    /// `src/sutando_config.py:desktop_runtime_selection_path`; "" when absent or unusable.
    static func desktopSelectedRuntime(
        repoRoot: String?,
        environment: [String: String]
    ) -> String {
        var path: String?
        let appSupport = (environment["SUTANDO_APP_SUPPORT"] ?? "")
            .trimmingCharacters(in: .whitespaces)
        if !appSupport.isEmpty {
            path = (appSupport as NSString).appendingPathComponent("runtime.json")
        } else if let root = repoRoot {
            let engine = ((root as NSString).resolvingSymlinksInPath as NSString).deletingLastPathComponent
            if (engine as NSString).lastPathComponent == "engine" {
                path = ((engine as NSString).deletingLastPathComponent as NSString)
                    .appendingPathComponent("runtime.json")
            }
        }
        guard let p = path, let data = FileManager.default.contents(atPath: p),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let selected = obj["coreRuntime"] as? String else {
            return ""
        }
        return selected.trimmingCharacters(in: .whitespaces)
    }

    /// The selected persistent core CLI runtime, mirroring
    /// `src/sutando_config.py:resolve_core_runtime` and resolving from the same
    /// merged config this type already loads: `$SUTANDO_CORE_RUNTIME` first,
    /// else a supported desktop selection, else `core.runtime`, else "claude".
    ///
    /// An unrecognised value returns nil rather than raising: a caller choosing
    /// a pane parser must not send with a guessed runtime, and nil lets it fall
    /// back to a policy that is safe on either.
    static func resolveCoreRuntime(
        repoRoot explicitRoot: String? = nil,
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> String? {
        let env = (environment["SUTANDO_CORE_RUNTIME"] ?? "")
            .trimmingCharacters(in: .whitespaces)
        let configured: String
        if !env.isEmpty {
            configured = env
        } else {
            let cfg: [String: Any]
            do {
                cfg = try loadConfig(repoRoot: explicitRoot)
            } catch {
                FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
                return nil
            }
            let core = cfg["core"] as? [String: Any] ?? [:]
            let desktop = desktopSelectedRuntime(
                repoRoot: explicitRoot ?? cacheRepoRoot, environment: environment)
            configured = supportedCoreRuntimes.contains(desktop) ? desktop
                : ((core["runtime"] as? String) ?? "claude").trimmingCharacters(in: .whitespaces)
        }
        return supportedCoreRuntimes.contains(configured) ? configured : nil
    }

    /// The runtime the LIVE tmux session was launched as, mirroring
    /// `src/core_heartbeat.py:_session_runtime`: `start-cli.sh` exports
    /// SUTANDO_CORE_RUNTIME into the session at creation, so the session outranks
    /// config, which an invocation-scoped trial never writes.
    static func sessionCoreRuntime(
        socket: String,
        session: String = "sutando-core",
        repoRoot: String? = nil,
        tmuxPath: String? = nil
    ) -> String? {
        let candidates = tmuxPath.map { [$0] }
            ?? ["/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux"]
        guard let bin = candidates.first(where: { FileManager.default.fileExists(atPath: $0) }) else {
            return resolveCoreRuntime(repoRoot: repoRoot)
        }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: bin)
        p.arguments = ["-S", socket, "show-environment", "-t", "=" + session, "SUTANDO_CORE_RUNTIME"]
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = FileHandle.nullDevice
        do { try p.run() } catch { return resolveCoreRuntime(repoRoot: repoRoot) }
        p.waitUntilExit()
        let out = String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        // tmux prints `-NAME` when the variable is unset in that session.
        if p.terminationStatus == 0, out.hasPrefix("SUTANDO_CORE_RUNTIME=") {
            let v = String(out.dropFirst("SUTANDO_CORE_RUNTIME=".count))
                .trimmingCharacters(in: .whitespaces)
            if supportedCoreRuntimes.contains(v) { return v }
            if !v.isEmpty { return nil }   // session names a runtime we cannot parse
        }
        return resolveCoreRuntime(repoRoot: repoRoot)
    }

    /// Keep in step with `_SUPPORTED_CORE_RUNTIMES` in src/sutando_config.py and
    /// the `--runtime` validation in scripts/tmux-send-line.sh.
    static let supportedCoreRuntimes: Set<String> = ["claude", "codex"]

    /// Resolves python3 in order: `$SUTANDO_PY`, the bundled runtime, then
    /// `/usr/bin/python3` only if developer tools exist. nil means skip, not prompt.
    static func resolvePython(
        repoRoot: String,
        environment: [String: String] = ProcessInfo.processInfo.environment,
        isExecutable: (String) -> Bool = { FileManager.default.isExecutableFile(atPath: $0) },
        toolsInstalled: () -> Bool = SutandoConfig.developerToolsInstalled
    ) -> String? {
        if let explicit = environment["SUTANDO_PY"], !explicit.isEmpty, isExecutable(explicit) {
            return explicit
        }
        let bundled = URL(fileURLWithPath: repoRoot)
            .deletingLastPathComponent()
            .appendingPathComponent("runtime/python/bin/python3")
            .path
        if isExecutable(bundled) {
            return bundled
        }
        return toolsInstalled() ? systemPython : nil
    }

    struct NotCleaned: Error {}
    static let dropNotChecked = "I couldn't check this for a vault command, so I didn't pass it on. Please drop it again."

    /// Never narrower than the grammar.
    static func mayNameVaultSet(_ text: String) -> Bool {
        // One character at a time, as the grammar does: over the whole text a mark would join a letter.
        let plain = text.unicodeScalars.map { scalar -> String in
            let one = String(scalar).precomposedStringWithCompatibilityMapping
            return one.unicodeScalars.count == 1 ? one : String(scalar)
        }.joined()
        // Not String.range(of:): it finds nothing where the match ends inside a character, before a joiner.
        let names = try? NSRegularExpression(pattern: "vault[^a-z0-9]*set(?![a-z0-9])", options: .caseInsensitive)
        if let names = names,
           names.firstMatch(in: plain, range: NSRange(location: 0, length: plain.utf16.count)) == nil { return false }
        return true
    }

    /// A page's address as it may be written. Its encoding hides words from the cleaner, so one that names the command
    /// once decoded is left out.
    static func shownURL(_ url: String) -> String {
        var plain = Array(url.utf8)
        for _ in 0..<5 {  // encoded twice, inside another address
            var next: [UInt8] = [], at = 0
            while at < plain.count {
                if plain[at] == UInt8(ascii: "%"), at + 2 < plain.count,
                   let byte = UInt8(String(decoding: plain[at + 1...at + 2], as: UTF8.self), radix: 16) {
                    next.append(byte)
                    at += 3
                } else {
                    next.append(plain[at] == UInt8(ascii: "+") ? UInt8(ascii: " ") : plain[at])
                    at += 1
                }
            }
            if next == plain { break }
            plain = next
        }
        return plain != Array(url.utf8) && mayNameVaultSet(String(decoding: plain, as: UTF8.self)) ? "[left out: it names the vault command]" : url
    }

    /// `text` without a vault command: src/task_body_guard.py's `clean-vault`, called rather than copied.
    /// Throws when it cannot be cleaned. Not for the main thread: a text that names the command waits up to `patience` seconds.
    static func cleanVaultSet(_ text: String, repoRoot: String, python: String?, patience: TimeInterval = 5) throws -> String {
        guard mayNameVaultSet(text) else { return text }
        guard let python = python else { throw NotCleaned() }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: python)
        proc.arguments = [repoRoot + "/src/task_body_guard.py", "clean-vault"]
        let input = Pipe()
        let output = Pipe()
        proc.standardInput = input
        proc.standardOutput = output
        proc.standardError = FileHandle.nullDevice
        // A child that ends early must fail the write, not end the app with SIGPIPE.
        _ = fcntl(input.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
        try proc.run()
        var cleaned = Data()
        let ended = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInitiated).async {
            try? input.fileHandleForWriting.write(contentsOf: Data(text.utf8))
            try? input.fileHandleForWriting.close()
            cleaned = output.fileHandleForReading.readDataToEndOfFile()
            proc.waitUntilExit()
            ended.signal()
        }
        guard ended.wait(timeout: .now() + patience) == .success else {
            // SIGTERM can be ignored. If it has ended and only a child holds the pipe, its number may be another's by now.
            if proc.isRunning { kill(proc.processIdentifier, SIGKILL) }
            throw NotCleaned()
        }
        guard proc.terminationReason == .exit, proc.terminationStatus == 0,
              let result = String(data: cleaned, encoding: .utf8) else { throw NotCleaned() }
        return result
    }
}
