import Foundation

/// Interview mode (GET/POST /api/v1/ai/mode, 2026-12-08): while on, Dorm-e answers only when called by name, or a
/// follow-up said within `followupS` seconds of its answer. Mirrors pi/dorme_ai/service.py Service.mode().
struct AIMode: Decodable {
    var interview: Bool
    var since: Double?
    var followupS: Double?
    var held: Int?
}

/// The robot's AI usage report (GET /api/v1/ai/usage, 2026-12-01). Mirrors pi/dorme_ai/report.py.
/// Counts, timings and quota numbers only: the robot never sends API keys or the words of a conversation.
/// Every field is optional so an older or newer robot never breaks decoding (keys arrive snake_case and are
/// converted by DORMEJSON.decoder).
struct AIUsageReport: Decodable {
    var generatedAt: Double?
    var policy: Policy?
    var today: Totals?
    var history: [Day]?
    var uploads: Uploads?
    var providers: [Provider]?

    struct Policy: Decodable {
        var freeOnly: Bool?
        var paidUsageDetected: Bool?
        var rules: [String]?
    }

    struct Latency: Decodable {
        var avg: Int?
        var p50: Int?
        var p90: Int?
    }

    /// Totals for one day (whole robot, one provider, or one model).
    struct Totals: Decodable {
        var day: String?
        var requests: Int?
        var ok: Int?
        var errors: Int?
        var refusedLocally: Int?
        var rateLimited: Int?
        var tokensIn: Int?
        var tokensOut: Int?
        var tokensReportedByProvider: Int?
        var tokensEstimated: Int?
        var images: Int?
        var cameraRequests: Int?
        var transcriptions: Int?
        var audioS: Double?
        var latencyMs: Latency?
        var turns: Int?
        var turnLatencyMs: Latency?
        var visionTurns: Int?
    }

    struct Day: Decodable, Identifiable {
        var day: String
        var byProvider: [String: Int]?
        var turns: Int?
        var id: String { day }
        var total: Int { (byProvider ?? [:]).values.reduce(0, +) }
    }

    struct Uploads: Decodable {
        var imagesToday: Int?
        var imagesCap: Int?
        var audioSToday: Double?
        var audioSCap: Double?
    }

    struct Quota: Decodable, Identifiable {
        var model: String?
        var limitRequests: Int?
        var remainingRequests: Int?
        var usedRequests: Int?
        var resetRequestsAt: Double?
        var limitTokens: Int?
        var remainingTokens: Int?
        var resetTokensAt: Double?
        var at: Double?
        var source: String?
        var id: String { model ?? "?" }
    }

    struct Reset: Decodable {
        var at: Double?
        var text: String?
        var source: String?
    }

    struct Spend: Decodable {
        var usd: Double?
        var todayUsd: Double?
        var source: String?
        var note: String?
    }

    struct Cooldown: Decodable, Identifiable {
        var model: String?
        var until: Double?
        var why: String?
        var id: String { model ?? "*" }
    }

    struct LastError: Decodable {
        var at: Double?
        var kind: String?
    }

    struct Provider: Decodable, Identifiable {
        var name: String
        var label: String?
        var keyPresent: Bool?
        var status: String?
        var statusDetail: String?
        var cooldowns: [Cooldown]?
        var modelsInUse: [String]?
        var today: Totals?
        var models: [String: Totals]?
        var lastOk: Double?
        var lastError: LastError?
        var quota: [Quota]?
        var reset: Reset?
        var spend: Spend?
        var notes: [String]?
        var dailyCap: Int?
        var id: String { name }
    }
}
