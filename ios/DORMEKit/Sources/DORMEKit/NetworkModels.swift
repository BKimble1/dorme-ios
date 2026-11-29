import Foundation

// MARK: - Network provisioning and recovery (2026-11-29; robot side pi/dorme_coord/netcfg.py, admin.py)

/// A known network the robot describes to the app (its own /etc/dorme/network_presets.json): server domain, EAP
/// method, username hint and the campus device-registration page. Nothing about any one network is built into the app.
public struct NetworkPreset: Codable, Equatable, Sendable {
    public var domain: String?
    public var eap: String?
    public var identityHint: String?
    public var registerUrl: String?
    public var note: String?

    public init(domain: String?, eap: String?, identityHint: String?, registerUrl: String? = nil, note: String? = nil) {
        self.domain = domain; self.eap = eap; self.identityHint = identityHint
        self.registerUrl = registerUrl; self.note = note
    }

    /// From the sealed Bluetooth reply {"presets": {ssid: {domain, eap, identity_hint, register_url, note}}}.
    public static func parse(_ value: Any?) -> [String: NetworkPreset] {
        guard let all = (value as? [String: Any])?["presets"] as? [String: Any] else { return [:] }
        var out: [String: NetworkPreset] = [:]
        for (ssid, raw) in all {
            guard let p = raw as? [String: Any] else { continue }
            out[ssid] = NetworkPreset(domain: p["domain"] as? String, eap: p["eap"] as? String,
                                      identityHint: p["identity_hint"] as? String,
                                      registerUrl: p["register_url"] as? String, note: p["note"] as? String)
        }
        return out
    }
}

/// One step of DORM-E's connection check. ok: true = passed, false = failed, nil = not reached / not applicable.
public struct NetworkCheck: Codable, Equatable, Sendable, Identifiable {
    public var id: String
    public var ok: Bool?
    public var text: String

    public init(id: String, ok: Bool?, text: String) { self.id = id; self.ok = ok; self.text = text }

    /// Short names for the check ids (the Bluetooth reply leaves passed steps without text to stay small).
    public var label: String { Self.labels[id] ?? id }
    public static let labels: [String: String] = [
        "radio": "Wi-Fi radio", "mac": "MAC address", "associated": "Joined a network", "address": "Got an address",
        "gateway": "Router answers", "dns": "Name lookup", "internet": "Internet", "clock": "Clock",
        "remote": "Remote access", "ssh": "Updates (SSH)",
    ]
}

/// GET /api/v1/network/diagnose
public struct NetworkDiagnosis: Codable, Equatable, Sendable {
    public var checks: [NetworkCheck]
    public var verdict: String
    public var isolationNote: String?
    public var mac: String?
    public var ssid: String?
    public var ipv4: [String]?
}

/// The compact Bluetooth form of the diagnosis: {"v": verdict, "mac", "ip", "c": [[id, ok, text], ...]}.
public struct BLEDiagnosis: Equatable, Sendable {
    public var verdict: String?
    public var mac: String?
    public var ip: String?
    public var checks: [NetworkCheck]

    public init?(_ value: Any?) {
        guard let obj = value as? [String: Any], let rows = obj["c"] as? [[Any]] else { return nil }
        verdict = obj["v"] as? String
        mac = obj["mac"] as? String
        ip = obj["ip"] as? String
        checks = rows.compactMap { row in
            guard let id = row.first as? String else { return nil }
            let ok = row.count > 1 ? row[1] as? Bool : nil
            let text = row.count > 2 ? (row[2] as? String ?? "") : ""
            return NetworkCheck(id: id, ok: ok, text: text)
        }
    }
}

/// A server certificate DORM-E saw while joining an enterprise network and did not trust yet. The owner compares it
/// with what their iPhone showed for the same network (Settings, Wi-Fi, the network's certificate) before trusting.
public struct CertReview: Equatable, Sendable {
    public var ssid: String?
    public var serverName: String?
    public var issuer: String?
    public var validUntil: String?
    public var names: [String]
    public var pinName: String?
    public var sha256: String
    public var selfSigned: Bool?
    public var domain: String?
    public var domainMatches: Bool
    public var partialChain: Bool

    /// SHA-256 as the phone shows it: upper-case pairs, grouped in fours for reading aloud.
    public var fingerprint: String {
        let pairs = stride(from: 0, to: sha256.count, by: 2).map { i -> String in
            let a = sha256.index(sha256.startIndex, offsetBy: i)
            let b = sha256.index(a, offsetBy: 2, limitedBy: sha256.endIndex) ?? sha256.endIndex
            return String(sha256[a..<b]).uppercased()
        }
        return stride(from: 0, to: pairs.count, by: 4).map { pairs[$0..<min($0 + 4, pairs.count)].joined(separator: " ") }
            .joined(separator: "  ")
    }

    /// From the compact Bluetooth reply (pi/dorme_coord/http_server.py compact_for_ble).
    public init?(compact value: Any?) {
        guard let o = value as? [String: Any], let sha = o["sha"] as? String else { return nil }
        ssid = o["ssid"] as? String
        serverName = o["cn"] as? String
        issuer = o["iss"] as? String
        validUntil = o["until"] as? String
        names = o["names"] as? [String] ?? []
        pinName = o["pin"] as? String
        sha256 = sha
        selfSigned = o["self"] as? Bool
        domain = o["dom"] as? String
        domainMatches = o["dm"] as? Bool ?? false
        partialChain = o["partial"] as? Bool ?? false
    }

    /// From GET /api/v1/network/wifi/pending_cert.
    public init?(pending: PendingCert) {
        let c = pending.cert
        guard let sha = c.pin.sha256 else { return nil }
        ssid = pending.ssid
        serverName = c.server.cn
        issuer = c.server.issuer
        validUntil = c.server.notAfter
        names = c.server.dnsNames ?? []
        pinName = c.pin.cn
        sha256 = sha
        selfSigned = c.pin.selfSigned
        domain = c.domain
        domainMatches = c.domainMatches
        partialChain = c.partialChain ?? false
    }
}

public struct PendingCert: Codable, Equatable, Sendable {
    public struct Cert: Codable, Equatable, Sendable {
        public var cn: String?
        public var issuer: String?
        public var notAfter: String?
        public var dnsNames: [String]?
        public var sha256: String?
        public var selfSigned: Bool?
    }
    public struct Summary: Codable, Equatable, Sendable {
        public var server: Cert
        public var pin: Cert
        public var domain: String?
        public var domainMatches: Bool
        public var partialChain: Bool?
    }
    public var ssid: String?
    public var cert: Summary
}

/// GET /api/v1/network/hotspot
public struct HotspotInfo: Codable, Equatable, Sendable {
    public var ssid: String?
    public var psk: String?
    public var ip: String?
    public var active: Bool?
    public var policy: String?
    public var requestLeftS: Int?
}

/// Public Bluetooth "netinfo": what someone standing at DORM-E needs (MAC for registration, why it is offline).
public struct NetInfo: Equatable, Sendable {
    public var mac: String?
    public var state: String?          // online, searching, offline, hotspot
    public var ssid: String?
    public var ip: String?
    public var offlineSeconds: Int?
    public var hotspotPolicy: String?
    public var maintenance: Bool

    public init(json: [String: Any]) {
        mac = json["mac"] as? String
        state = json["st"] as? String
        ssid = json["ssid"] as? String
        ip = json["ip"] as? String
        offlineSeconds = json["off"] as? Int
        hotspotPolicy = json["pol"] as? String
        maintenance = (json["mt"] as? Int) == 1
    }

    public var summary: String {
        switch state {
        case "online": return "On \(ssid ?? "Wi-Fi")"
        case "searching": return "Looking for a saved network"
        case "offline":
            let m = (offlineSeconds ?? 0) / 60
            return "No saved network has worked" + (m > 0 ? " for \(m) min" : "")
        case "hotspot": return "Running its maintenance network"
        default: return ssid.map { "On \($0)" } ?? "Network state unknown"
        }
    }
}

/// GET /api/v1/network/wifi/result: the last switch (ok nil while joining).
public struct WifiResult: Codable, Equatable, Sendable {
    public var ok: Bool?
    public var ssid: String?
    public var reason: String?
    public var message: String?
    public var ipv4: [String]?
}

/// Wi-Fi details the app sends (over Bluetooth sealed, or over Wi-Fi to the API). Builds the same dictionary
/// pi/dorme_coord/netcfg.py validates: psk (WPA2/WPA3 personal), sae (WPA3 only), eap (enterprise), or open.
public struct WifiCredentials: Equatable, Sendable {
    public enum Kind: String, Sendable, CaseIterable { case personal, wpa3, enterprise, open }
    public var ssid: String
    public var kind: Kind
    public var password = ""
    public var username = ""
    public var domain = ""
    public var method = "peap"          // peap, ttls
    public var phase2 = "mschapv2"      // mschapv2, pap (ttls only)
    public var anonymous = ""
    public var hidden = false

    public init(ssid: String, kind: Kind) { self.ssid = ssid; self.kind = kind }

    /// Fills enterprise settings from a known network the robot described.
    public mutating func apply(_ preset: NetworkPreset?) {
        guard let preset else { return }
        kind = .enterprise
        if domain.isEmpty, let d = preset.domain { domain = d }
        if let m = preset.eap { method = m }
    }

    /// nil = ready to send; otherwise what is missing.
    public var problem: String? {
        if ssid.isEmpty || ssid.utf8.count > 32 { return "Network name must be 1 to 32 bytes." }
        switch kind {
        case .personal, .wpa3:
            if password.count < 8 || password.count > 64 { return "Wi-Fi passwords are 8 to 64 characters." }
        case .enterprise:
            if username.isEmpty { return "Enter the username." }
            if password.isEmpty { return "Enter the password." }
            if domain.isEmpty { return "Enter the server domain (for example school.edu) so DORM-E can check the network is real." }
            if method == "peap" && phase2 != "mschapv2" { return "PEAP uses MSCHAPv2." }
        case .open:
            break
        }
        return nil
    }

    public var dictionary: [String: Any] {
        var out: [String: Any] = ["ssid": ssid]
        switch kind {
        case .personal: out["psk"] = password
        case .wpa3: out["psk"] = password; out["sae"] = true
        case .enterprise:
            var eap: [String: Any] = ["identity": username, "password": password, "domain": domain,
                                      "method": method, "phase2": phase2]
            if !anonymous.isEmpty { eap["anonymous"] = anonymous }
            out["eap"] = eap
        case .open: break
        }
        if hidden { out["hidden"] = true }
        return out
    }
}
