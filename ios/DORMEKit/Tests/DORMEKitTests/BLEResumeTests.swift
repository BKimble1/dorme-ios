import CryptoKit
import XCTest
@testable import DORMEKit

/// spec/fixtures/ble_resume.json was made by the robot's Python code (pi/tools/make_resume_vector.py) with fixed
/// keys and nonces: a phone that paired before re-opens a Bluetooth session with its token, then seals a command.
final class BLEResumeTests: XCTestCase {
    struct Fixture: Decodable {
        let phone_private_hex, phone_public_hex, robot_public_hex, sid, token_secret, token_hash_hex, hello_hex: String
        let welcome_blob_hex, session_key_hex, cmd_plain_utf8, cmd_nonce_hex, cmd_blob_hex, reply_blob_hex: String
        let welcome: BLEWelcome
    }

    func load() throws -> Fixture {
        let url = FixtureDecodingTests.fixtures.appendingPathComponent("ble_resume.json")
        return try JSONDecoder().decode(Fixture.self, from: Data(contentsOf: url))
    }

    func pairing(_ f: Fixture) throws -> BLEPairing {
        BLEPairing(privateKey: try .init(rawRepresentation: Data(hex: f.phone_private_hex)!))
    }

    func testTokenPartsAndHello() throws {
        let f = try load()
        let parts = try XCTUnwrap(BLEPairing.tokenParts("\(f.sid).\(f.token_secret)"))
        XCTAssertEqual(parts.sid, f.sid)
        XCTAssertEqual(parts.hash, Data(hex: f.token_hash_hex)!)
        XCTAssertEqual(try pairing(f).resumeHello(sid: f.sid), Data(hex: f.hello_hex)!)
        XCTAssertNil(BLEPairing.tokenParts("no-dot"))
        XCTAssertNil(BLEPairing.tokenParts("short.secret"))
    }

    func testOpensTheResumeWelcome() throws {
        let f = try load()
        let (welcome, key) = try pairing(f).openResume(Data(hex: f.welcome_blob_hex)!, tokenHash: Data(hex: f.token_hash_hex)!)
        XCTAssertEqual(welcome, f.welcome)
        XCTAssertEqual(welcome.token, "")
        XCTAssertEqual(key.withUnsafeBytes { Data($0) }, Data(hex: f.session_key_hex)!)
        var wrong = Data(hex: f.token_hash_hex)!
        wrong[0] ^= 1
        XCTAssertThrowsError(try pairing(f).openResume(Data(hex: f.welcome_blob_hex)!, tokenHash: wrong))
    }

    func testSealsCommandsAndOpensReplies() throws {
        let f = try load()
        let key = SymmetricKey(data: Data(hex: f.session_key_hex)!)
        let sealed = try pairing(f).sealCommand(Data(f.cmd_plain_utf8.utf8), key: key,
                                                nonce: try AES.GCM.Nonce(data: Data(hex: f.cmd_nonce_hex)!))
        XCTAssertEqual(sealed, Data(hex: f.cmd_blob_hex)!)
        let reply = try BLEPairing.openReply(Data(hex: f.reply_blob_hex)!, key: key)
        let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: reply) as? [String: Any])
        XCTAssertEqual(obj["ok"] as? Bool, true)
        let diag = try XCTUnwrap(BLEDiagnosis(obj["result"]))
        XCTAssertEqual(diag.mac, "dc:a6:32:12:34:56")
        XCTAssertEqual(diag.checks.map(\.id), ["radio", "associated"])
        XCTAssertEqual(diag.checks[1].ok, false)
    }
}

final class WifiCredentialsTests: XCTestCase {
    func testCampusPresetNeedsUsernameAndChecksTheServer() {
        var c = WifiCredentials(ssid: "Campus Secure", kind: .personal)
        let presets = NetworkPreset.parse(["presets": ["Campus Secure": ["domain": "campus.example.edu", "eap": "peap",
                                                                         "identity_hint": "username"]]] as [String: Any])
        c.apply(presets["Campus Secure"])
        XCTAssertEqual(presets["Campus Secure"]?.identityHint, "username")
        XCTAssertEqual(c.kind, .enterprise)
        XCTAssertEqual(c.domain, "campus.example.edu")
        XCTAssertNotNil(c.problem)
        c.username = "firstname_lastname"
        c.password = "pw"
        XCTAssertNil(c.problem)
        let eap = c.dictionary["eap"] as? [String: Any]
        XCTAssertEqual(eap?["domain"] as? String, "campus.example.edu")
        XCTAssertEqual(eap?["method"] as? String, "peap")
        XCTAssertNil(c.dictionary["psk"])
    }

    func testPersonalWpa3AndOpen() {
        var c = WifiCredentials(ssid: "iPhone", kind: .personal)
        c.password = "short"
        XCTAssertNotNil(c.problem)
        c.password = "longenough"
        XCTAssertEqual(c.dictionary["psk"] as? String, "longenough")
        c.kind = .wpa3
        XCTAssertEqual(c.dictionary["sae"] as? Bool, true)
        let open = WifiCredentials(ssid: "Guest", kind: .open)
        XCTAssertNil(open.problem)
        XCTAssertEqual(open.dictionary.count, 1)
    }

    func testFingerprintGrouping() throws {
        let c = try XCTUnwrap(CertReview(compact: ["sha": String(repeating: "ab", count: 32), "dm": true, "cn": "radius.campus.example.edu"] as [String: Any]))
        XCTAssertTrue(c.fingerprint.hasPrefix("AB AB AB AB  AB"))
        XCTAssertTrue(c.domainMatches)
    }
}
