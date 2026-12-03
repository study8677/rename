import Foundation

/// Thin wrapper around the `rename` CLI installed elsewhere on the user's
/// machine. The Swift app is a viewer/controller — all real work happens in
/// the Python CLI we invoke here.
enum RenameCLIError: Error, LocalizedError {
    case notFound
    case failed(stderr: String, code: Int32)
    case decodeFailed(String)

    var errorDescription: String? {
        switch self {
        case .notFound:
            return NSLocalizedString("rename_not_found", comment: "")
        case .failed(let stderr, let code):
            let trimmed = stderr.trimmingCharacters(in: .whitespacesAndNewlines)
            return String(
                format: NSLocalizedString("rename_command_failed_%d_%@", comment: ""),
                code, trimmed
            )
        case .decodeFailed(let msg):
            return String(format: NSLocalizedString("rename_decode_failed_%@", comment: ""), msg)
        }
    }
}

struct RenameCLI {
    /// Resolved path to the `rename` executable on disk. ``nil`` means we
    /// could not find one — show an error in the menu bar.
    let executable: URL

    /// Try $PATH first, then a handful of common install locations. A `.app`
    /// bundle's PATH is restricted, so falling back to absolute paths matters.
    static func locate() -> RenameCLI? {
        let candidates = [
            ProcessInfo.processInfo.environment["RENAME_BIN"],
            Self.whichRename(),
            ("~/.local/bin/rename" as NSString).expandingTildeInPath,
            "/opt/homebrew/bin/rename",
            "/usr/local/bin/rename",
            "/usr/bin/rename",
        ]
        for raw in candidates {
            guard let raw, !raw.isEmpty else { continue }
            let url = URL(fileURLWithPath: raw)
            if FileManager.default.isExecutableFile(atPath: url.path) {
                return RenameCLI(executable: url)
            }
        }
        return nil
    }

    private static func whichRename() -> String? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-l", "-c", "command -v rename"]
        let out = Pipe()
        p.standardOutput = out
        p.standardError = Pipe()
        do {
            try p.run()
            p.waitUntilExit()
        } catch {
            return nil
        }
        guard p.terminationStatus == 0 else { return nil }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        let s = String(data: data, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return (s?.isEmpty ?? true) ? nil : s
    }

    // MARK: - Generic runner ------------------------------------------------

    @discardableResult
    func run(_ args: [String], timeout: TimeInterval = 60) throws -> Data {
        try capture(args, timeout: timeout).stdout
    }

    private func capture(_ args: [String], timeout: TimeInterval?) throws
        -> (stdout: Data, stderr: String)
    {
        // A child can fill a pipe and block before it exits. File-backed
        // output lets it finish even when a session list is large.
        let files = FileManager.default
        let directory = files.temporaryDirectory.appendingPathComponent(
            "rename-cli-\(UUID().uuidString)", isDirectory: true
        )
        try files.createDirectory(
            at: directory, withIntermediateDirectories: false,
            attributes: [.posixPermissions: 0o700]
        )
        defer { try? files.removeItem(at: directory) }

        let stdoutURL = directory.appendingPathComponent("stdout")
        let stderrURL = directory.appendingPathComponent("stderr")
        try Data().write(to: stdoutURL)
        try Data().write(to: stderrURL)
        let stdout = try FileHandle(forWritingTo: stdoutURL)
        defer { try? stdout.close() }
        let stderr = try FileHandle(forWritingTo: stderrURL)
        defer { try? stderr.close() }

        let p = Process()
        p.executableURL = executable
        p.arguments = args
        p.standardOutput = stdout
        p.standardError = stderr
        try p.run()

        if let timeout {
            let deadline = ProcessInfo.processInfo.systemUptime + timeout
            while p.isRunning, ProcessInfo.processInfo.systemUptime < deadline {
                Thread.sleep(forTimeInterval: 0.05)
            }
            if p.isRunning {
                p.terminate()
                Thread.sleep(forTimeInterval: 0.2)
                if p.isRunning { p.interrupt() }
                throw POSIXError(.ETIMEDOUT)
            }
        }
        p.waitUntilExit()
        let stderrText = String(decoding: try Data(contentsOf: stderrURL), as: UTF8.self)
        if p.terminationStatus != 0 {
            throw RenameCLIError.failed(stderr: stderrText, code: p.terminationStatus)
        }
        return (try Data(contentsOf: stdoutURL), stderrText)
    }

    // MARK: - Typed commands ------------------------------------------------

    func status() throws -> RenameStatus {
        let data = try run(["status", "--json"], timeout: 30)
        return try decode(RenameStatus.self, from: data)
    }

    func list(tool: String? = nil, limit: Int = 200) throws -> [SessionPlan] {
        var args = ["list", "--json", "--limit", String(limit)]
        if let tool { args += ["--tool", tool] }
        let data = try run(args, timeout: 120)
        return try decode([SessionPlan].self, from: data)
    }

    func stats() throws -> RenameStats {
        let data = try run(["stats", "--json"], timeout: 60)
        return try decode(RenameStats.self, from: data)
    }

    func search(query: String, content: Bool = false, limit: Int = 100) throws -> [SearchHit] {
        var args = ["search", query, "--json", "--limit", String(limit)]
        if content { args.append("--content") }
        let data = try run(args, timeout: 120)
        return try decode([SearchHit].self, from: data)
    }

    /// Synchronously trigger `rename once --session <id>`. Blocks until the
    /// rename completes (or the namer call times out). Returns the stderr/log
    /// text the CLI emitted so the caller can show "renamed N of M".
    @discardableResult
    func renameSession(id: String, tool: String? = nil) throws -> String {
        var args = ["once", "--session", id]
        if let tool { args += ["--tool", tool] }
        return try runReturningStderr(args)
    }

    /// User-initiated full historical rename pass (the GUI "Rename historical
    /// sessions" button). Can take a long time — every backlog session may
    /// trigger a namer call. Caller should put this on a background queue and
    /// show a spinner.
    @discardableResult
    func renameHistorical(dryRun: Bool = false) throws -> String {
        var args = ["once", "--historical", "--all"]
        if dryRun { args.append("--dry-run") }
        return try runReturningStderr(args)
    }

    private func runReturningStderr(_ args: [String]) throws -> String {
        // Rename passes can run for a long time, especially the historical pass.
        try capture(args, timeout: nil).stderr
    }

    private func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        do {
            return try JSONDecoder().decode(T.self, from: data)
        } catch {
            let preview = String(data: data.prefix(200), encoding: .utf8) ?? "<binary>"
            throw RenameCLIError.decodeFailed("\(error.localizedDescription) — got: \(preview)")
        }
    }
}

/// Search result shape (from `rename search --json`).
struct SearchHit: Codable, Identifiable, Hashable {
    let tool: String
    let id: String
    let title: String?
    let idleSeconds: Int
    let cwd: String?
    let snippet: String?

    enum CodingKeys: String, CodingKey {
        case tool, id, title
        case idleSeconds = "idle_seconds"
        case cwd, snippet
    }
}
