import SwiftUI
import UIKit
import DORMEKit

// Shared pieces of DORM-E's Wi-Fi setup (2026-11-29): used over Bluetooth (BluetoothSetupView) and over Wi-Fi
// (WifiNetworksView). Robot side: pi/dorme_coord/netcfg.py and admin.py.

/// DORM-E's fixed Wi-Fi MAC, with copy and the campus registration page when one is known.
struct MacAddressRow: View {
    let mac: String?
    var registerURL: String? = nil
    @State private var copied = false

    var body: some View {
        if let mac {
            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    LabeledContent("Wi-Fi MAC", value: mac.uppercased()).monospaced()
                    Button(copied ? "Copied" : "Copy") {
                        UIPasteboard.general.string = mac.uppercased()
                        copied = true
                    }
                    .buttonStyle(.borderless)
                }
                if let link = registrationLink {
                    Link("Register this MAC (campus devices)", destination: link).font(.footnote)
                }
            }
        }
    }

    private var registrationLink: URL? {
        registerURL.flatMap(URL.init(string:))
    }
}

/// The Wi-Fi details form: personal (WPA2/WPA3), WPA3 only, enterprise (PEAP/TTLS with a server domain), or open.
struct CredentialsForm: View {
    @Binding var creds: WifiCredentials
    var preset: NetworkPreset? = nil

    var body: some View {
        Section {
            TextField("Network name", text: $creds.ssid).textInputAutocapitalization(.never).autocorrectionDisabled()
            Picker("Security", selection: $creds.kind) {
                Text("Password (WPA2/WPA3)").tag(WifiCredentials.Kind.personal)
                Text("WPA3 only").tag(WifiCredentials.Kind.wpa3)
                Text("Username + password").tag(WifiCredentials.Kind.enterprise)
                Text("Open").tag(WifiCredentials.Kind.open)
            }
            if creds.kind == .enterprise {
                TextField(preset?.identityHint.map { "Username (\($0))" } ?? "Username", text: $creds.username)
                    .textInputAutocapitalization(.never).autocorrectionDisabled().textContentType(.username)
            }
            if creds.kind != .open {
                SecureField("Password", text: $creds.password).textContentType(.password)
            }
            if creds.kind == .enterprise {
                TextField("Server domain (e.g. school.edu)", text: $creds.domain)
                    .textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.URL)
            }
            Toggle("Hidden network", isOn: $creds.hidden)
        } footer: {
            footer
        }
        if creds.kind == .enterprise {
            Section("Advanced") {
                Picker("Method", selection: $creds.method) {
                    Text("PEAP").tag("peap")
                    Text("TTLS").tag("ttls")
                }
                Picker("Inside the tunnel", selection: $creds.phase2) {
                    Text("MSCHAPv2").tag("mschapv2")
                    if creds.method == "ttls" { Text("PAP").tag("pap") }
                }
                TextField("Anonymous identity (optional)", text: $creds.anonymous)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
            }
            .onChange(of: creds.method) { _, m in if m == "peap" { creds.phase2 = "mschapv2" } }
        }
    }

    private static let storageNote = "DORM-E checks the network's certificate against the domain before it sends the password. "
        + "If the certificate is new to DORM-E you will be asked to compare it with your iPhone's. "
        + "The password is kept on DORM-E's memory card, readable only by its system account; anyone holding "
        + "the card could read it. A campus device network with MAC registration avoids storing your password."

    private var enterpriseNote: String {
        guard let note = preset?.note, !note.isEmpty else { return Self.storageNote }
        return note + " " + Self.storageNote
    }

    @ViewBuilder private var footer: some View {
        if creds.kind == .enterprise {
            Text(enterpriseNote)
        } else if creds.kind == .personal {
            Text("Works for home Wi-Fi and an iPhone hotspot (turn on Settings > Personal Hotspot and Maximise Compatibility if DORM-E cannot see it).")
        }
    }
}

/// Shows a server certificate DORM-E has not seen before, for the owner to compare with their iPhone.
struct CertReviewView: View {
    let cert: CertReview
    var busy = false
    var onTrust: () -> Void

    var body: some View {
        Section {
            LabeledContent("Server", value: cert.serverName ?? "unknown")
            if !cert.names.isEmpty { LabeledContent("Names", value: cert.names.joined(separator: ", ")) }
            if let issuer = cert.issuer { LabeledContent("Issued by", value: issuer) }
            if let until = cert.validUntil { LabeledContent("Valid until", value: until) }
            LabeledContent("Will trust", value: cert.pinName ?? "this certificate")
            VStack(alignment: .leading, spacing: 4) {
                Text("SHA-256").font(.caption).foregroundStyle(.secondary)
                Text(cert.fingerprint).font(.caption.monospaced()).textSelection(.enabled)
            }
            if cert.domainMatches {
                Label("Matches \(cert.domain ?? "the domain")", systemImage: "checkmark.seal").foregroundStyle(Theme.good)
            } else {
                Label("Not for \(cert.domain ?? "this domain"): DORM-E will not trust it", systemImage: "xmark.seal")
                    .foregroundStyle(Theme.bad)
            }
            if cert.partialChain {
                Text("The network did not send its root certificate, so DORM-E pins the highest one it saw. This setup is not yet tested on the robot.")
                    .font(.footnote).foregroundStyle(Theme.warn)
            }
            Button(busy ? "Trusting" : "Trust and join") { onTrust() }
                .disabled(!cert.domainMatches || busy)
        } header: {
            Text("Check the network's certificate")
        } footer: {
            Text("On your iPhone, join the same network in Settings > Wi-Fi. When it shows the certificate, tap More Details and compare the server name and issuer with these. Only trust it if they match. DORM-E has not sent your password yet.")
        }
    }
}

/// DORM-E's step-by-step connection check.
struct DiagnosticsList: View {
    let checks: [NetworkCheck]
    let verdict: String?
    var note: String? = nil

    var body: some View {
        Section {
            ForEach(checks) { c in
                HStack(alignment: .top) {
                    Image(systemName: c.ok == true ? "checkmark.circle.fill" : (c.ok == false ? "xmark.circle.fill" : "minus.circle"))
                        .foregroundStyle(c.ok == true ? Theme.good : (c.ok == false ? Theme.bad : Color.secondary))
                    VStack(alignment: .leading, spacing: 2) {
                        Text(c.label)
                        if !c.text.isEmpty { Text(c.text).font(.caption).foregroundStyle(.secondary) }
                    }
                }
            }
        } header: {
            Text("Connection check")
        } footer: {
            VStack(alignment: .leading, spacing: 6) {
                if let verdict { Text(verdict).bold() }
                if let note { Text(note) }
            }
        }
    }
}
