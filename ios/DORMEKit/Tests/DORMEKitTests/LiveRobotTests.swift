import Foundation
import XCTest
@testable import DORMEKit

/// Runs only in CI, against the real coordinator code in simulator mode (pi/dorme_coord, --backend sim),
/// using Apple's URLSession / URLSessionWebSocketTask: the same networking stack the iPhone app uses.
/// Env: DORME_SIM_URL (http://127.0.0.1:port), DORME_SIM_PIN, DORME_SIM_FACE (the simulator's face state file).
final class LiveRobotTests: XCTestCase {
    private var env: [String: String] { ProcessInfo.processInfo.environment }

    private func json(_ data: Data) -> [String: Any] {
        (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
    }

    private func post(_ url: String, _ body: [String: Any], token: String? = nil) async throws -> (Int, [String: Any]) {
        var req = URLRequest(url: URL(string: url)!)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if let token { req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
        req.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data, response) = try await URLSession.shared.data(for: req)
        return ((response as? HTTPURLResponse)?.statusCode ?? 0, json(data))
    }

    func testPairStreamAndDecodeRealState() async throws {
        guard let base = env["DORME_SIM_URL"], let pin = env["DORME_SIM_PIN"] else { throw XCTSkip("No simulator robot") }

        let (infoData, infoResponse) = try await URLSession.shared.data(from: URL(string: base + "/api/v1/info")!)
        XCTAssertEqual((infoResponse as? HTTPURLResponse)?.statusCode, 200)
        XCTAssertEqual(json(infoData)["name"] as? String, "DORM-E")

        let (status, pairReply) = try await post(base + "/api/v1/pair", ["pin": pin, "client_name": "ci"])
        XCTAssertEqual(status, 200, "\(pairReply)")
        let token = try XCTUnwrap((pairReply["result"] as? [String: Any])?["token"] as? String)

        var request = URLRequest(url: URL(string: base.replacingOccurrences(of: "http://", with: "ws://") + "/api/v1/ws")!)
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue(token, forHTTPHeaderField: "X-DORME-Token")      // exactly what the app sends
        request.timeoutInterval = 5          // the app uses the same 5 s
        let task = URLSession.shared.webSocketTask(with: request)
        task.resume()
        var types: [String] = []
        var hello: [String: Any]?
        let deadline = Date().addingTimeInterval(15)
        while Date() < deadline, types.filter({ $0 == "state" }).count < 8 {
            let message = try await task.receive()
            guard case .string(let text) = message else { continue }
            let obj = json(Data(text.utf8))
            let type = obj["type"] as? String ?? "?"
            if type == "hello" { hello = obj }
            types.append(type)
            if types.count % 4 == 0 { task.sendPing { _ in } }
        }
        task.cancel(with: .normalClosure, reason: nil)
        XCTAssertEqual(types.first, "hello")
        XCTAssertGreaterThanOrEqual(types.filter { $0 == "state" }.count, 8, "\(types)")

        let stateJSON = try JSONSerialization.data(withJSONObject: try XCTUnwrap(hello?["state"]))
        let state = try DORMEJSON.decoder.decode(RobotState.self, from: stateJSON)
        let health = try XCTUnwrap(state.health, "robot sent no health")
        XCTAssertNotNil(health.part("ESP32_U7"))
        XCTAssertNotNil(health.part("PI4"))

        var sysReq = URLRequest(url: URL(string: base + "/api/v1/system")!)
        sysReq.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        let (sysData, _) = try await URLSession.shared.data(for: sysReq)
        let system = try DORMEJSON.decoder.decode(SystemReport.self, from: sysData)
        XCTAssertTrue(system.parts.contains { $0.id == "PI4" })
    }

    func testSealedWifiOpensOnTheRobot() async throws {
        guard let base = env["DORME_SIM_URL"], let facePath = env["DORME_SIM_FACE"] else { throw XCTSkip("No simulator robot") }
        // What the BLE bridge does when the phone writes CODE: the robot shows its code and QR.
        let (codeStatus, _) = try await post(base + "/api/v1/ble/code", [:])
        XCTAssertEqual(codeStatus, 200)
        try await Task.sleep(nanoseconds: 500_000_000)
        // In the simulator the "screen" is a file; read the QR the robot would draw.
        let face = json(try Data(contentsOf: URL(fileURLWithPath: facePath)))
        let qr = try XCTUnwrap(PairingQR(try XCTUnwrap(face["qr"] as? String)), "no QR on the robot's screen: \(face)")
        let sealed = try WifiSeal.seal(["ssid": "CI Network", "psk": "correct horse battery"], for: qr)
        let (status, reply) = try await post(base + "/api/v1/ble/wifi", ["blob": sealed.base64EncodedString()])
        XCTAssertEqual(status, 200, "\(reply)")
        XCTAssertEqual(reply["ok"] as? Bool, true)
        // The code is used up: the same sealed blob is refused now.
        let (again, _) = try await post(base + "/api/v1/ble/wifi", ["blob": sealed.base64EncodedString()])
        XCTAssertNotEqual(again, 200)
    }

    private func get(_ url: String, token: String) async throws -> Data {
        var req = URLRequest(url: URL(string: url)!)
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        return try await URLSession.shared.data(for: req).0
    }

    private func pairToken(_ base: String, _ pin: String) async throws -> String {
        let (status, reply) = try await post(base + "/api/v1/pair", ["pin": pin, "client_name": "ci-network"])
        XCTAssertEqual(status, 200, "\(reply)")
        return try XCTUnwrap((reply["result"] as? [String: Any])?["token"] as? String)
    }

    /// 2026-11-29: a campus enterprise network over Wi-Fi: the robot refuses to trust an unknown campus certificate silently,
    /// the app decodes it for review, and only the reviewed fingerprint is accepted.
    func testEnterpriseCertificateReviewAgainstTheRobot() async throws {
        guard let base = env["DORME_SIM_URL"], let pin = env["DORME_SIM_PIN"] else { throw XCTSkip("No simulator robot") }
        let token = try await pairToken(base, pin)
        let status = try DORMEJSON.decoder.decode(WifiStatus.self, from: try await get(base + "/api/v1/network/wifi", token: token))
        XCTAssertNotNil(status.mac)
        let scan = try DORMEJSON.decoder.decode(WifiScan.self, from: try await get(base + "/api/v1/network/wifi/scan", token: token))
        let campus = try XCTUnwrap(scan.networks.first { $0.preset != nil }, "the robot described no known network")
        var creds = WifiCredentials(ssid: campus.ssid, kind: .enterprise)
        creds.apply(campus.preset)
        creds.username = "ci_user"
        creds.password = "not-a-real-password"
        XCTAssertNil(creds.problem)
        var body = creds.dictionary
        body["connect"] = true
        let (code, reply) = try await post(base + "/api/v1/network/wifi", body, token: token)
        XCTAssertEqual(code, 200, "\(reply)")
        let result = try DORMEJSON.decoder.decode(WifiResult.self, from: try await get(base + "/api/v1/network/wifi/result", token: token))
        XCTAssertEqual(result.reason, "CERT_UNTRUSTED")
        let pending = try DORMEJSON.decoder.decode(PendingCert.self, from: try await get(base + "/api/v1/network/wifi/pending_cert", token: token))
        let cert = try XCTUnwrap(CertReview(pending: pending))
        XCTAssertTrue(cert.domainMatches)
        XCTAssertEqual(cert.domain, campus.preset?.domain)
        let (wrong, _) = try await post(base + "/api/v1/network/wifi/trust", ["ssid": campus.ssid, "sha256": String(repeating: "0", count: 64)], token: token)
        XCTAssertNotEqual(wrong, 200)
        let (ok, okReply) = try await post(base + "/api/v1/network/wifi/trust", ["ssid": campus.ssid, "sha256": cert.sha256], token: token)
        XCTAssertEqual(ok, 200, "\(okReply)")
        let after = try DORMEJSON.decoder.decode(WifiResult.self, from: try await get(base + "/api/v1/network/wifi/result", token: token))
        XCTAssertEqual(after.ok, true)
        let diag = try DORMEJSON.decoder.decode(NetworkDiagnosis.self, from: try await get(base + "/api/v1/network/diagnose", token: token))
        XCTAssertFalse(diag.checks.isEmpty)
    }

    /// 2026-11-29: Bluetooth recovery with the phone's existing pairing (no screen code), then a sealed command.
    /// Uses the loopback endpoints the robot's BLE bridge calls, with the app's own crypto.
    func testBluetoothResumeAndSealedCommand() async throws {
        guard let base = env["DORME_SIM_URL"], let pin = env["DORME_SIM_PIN"] else { throw XCTSkip("No simulator robot") }
        let token = try await pairToken(base, pin)
        let parts = try XCTUnwrap(BLEPairing.tokenParts(token))
        let pairing = BLEPairing()
        let (status, reply) = try await post(base + "/api/v1/ble/resume",
                                             ["pub": pairing.publicKey.base64EncodedString(), "sid": parts.sid])
        XCTAssertEqual(status, 200, "\(reply)")
        let blob = try XCTUnwrap(Data(base64Encoded: try XCTUnwrap((reply["result"] as? [String: Any])?["blob"] as? String)))
        let (welcome, key) = try pairing.openResume(blob, tokenHash: parts.hash)
        XCTAssertEqual(welcome.token, "")
        let sealed = try pairing.sealCommand(["op": "wifi.diagnose"], key: key)
        let (cmdStatus, cmdReply) = try await post(base + "/api/v1/ble/cmd", ["blob": sealed.base64EncodedString()])
        XCTAssertEqual(cmdStatus, 200, "\(cmdReply)")
        let answer = try XCTUnwrap(Data(base64Encoded: try XCTUnwrap((cmdReply["result"] as? [String: Any])?["blob"] as? String)))
        XCTAssertLessThanOrEqual(answer.count + 1, 512)
        let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: try BLEPairing.openReply(answer, key: key)) as? [String: Any])
        XCTAssertEqual(obj["ok"] as? Bool, true, "\(obj)")
        XCTAssertNotNil(BLEDiagnosis(obj["result"]))
        let (bad, _) = try await post(base + "/api/v1/ble/resume", ["pub": pairing.publicKey.base64EncodedString(), "sid": "00000000"])
        XCTAssertEqual(bad, 403)
    }
}
