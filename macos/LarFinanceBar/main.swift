import AppKit
import Foundation
import Security
import SwiftUI

// MARK: - Adaptive Apple-Native Palette (Zero Purple)

enum AppearanceMode: String, CaseIterable, Identifiable {
    case system
    case light
    case dark

    var id: String { rawValue }

    var title: String {
        switch self {
        case .system: return "Sistema"
        case .light: return "Claro"
        case .dark: return "Escuro"
        }
    }

    var nsAppearance: NSAppearance? {
        switch self {
        case .system: return nil
        case .light: return NSAppearance(named: .aqua)
        case .dark: return NSAppearance(named: .darkAqua)
        }
    }
}

enum Palette {
    private static func dynamic(light: (CGFloat, CGFloat, CGFloat), dark: (CGFloat, CGFloat, CGFloat)) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            let isDark = appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            let c = isDark ? dark : light
            return NSColor(srgbRed: c.0 / 255.0, green: c.1 / 255.0, blue: c.2 / 255.0, alpha: 1.0)
        })
    }

    static let bronze = dynamic(light: (154, 107, 32), dark: (224, 170, 80))
    static let bronzeFill = dynamic(light: (182, 129, 48), dark: (224, 170, 80))
    static let bronzeInkOnFill = dynamic(light: (255, 255, 255), dark: (26, 27, 30))

    static let emerald = dynamic(light: (15, 122, 91), dark: (52, 211, 153))
    static let terracotta = dynamic(light: (194, 66, 56), dark: (232, 113, 102))
    static let steel = dynamic(light: (33, 97, 132), dark: (104, 173, 210))

    static let hairline = Color.primary.opacity(0.085)
    static let wash = Color.primary.opacity(0.045)
    static let washHover = Color.primary.opacity(0.085)
    static let track = Color.primary.opacity(0.09)
}

// MARK: - Native Popover Vibrancy Background

struct VisualEffectBackground: NSViewRepresentable {
    var material: NSVisualEffectView.Material = .popover
    var blendingMode: NSVisualEffectView.BlendingMode = .behindWindow

    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = material
        view.blendingMode = blendingMode
        view.state = .active
        return view
    }

    func updateNSView(_ nsView: NSVisualEffectView, context: Context) {
        nsView.material = material
        nsView.blendingMode = blendingMode
        nsView.state = .active
    }
}

struct PopoverSurface: View {
    let previewStyle: ColorScheme?

    var body: some View {
        if let scheme = previewStyle {
            if scheme == .dark {
                LinearGradient(
                    colors: [
                        Color(red: 0.16, green: 0.165, blue: 0.18),
                        Color(red: 0.125, green: 0.13, blue: 0.145),
                    ],
                    startPoint: .top,
                    endPoint: .bottom
                )
            } else {
                LinearGradient(
                    colors: [
                        Color(red: 0.975, green: 0.972, blue: 0.966),
                        Color(red: 0.945, green: 0.942, blue: 0.935),
                    ],
                    startPoint: .top,
                    endPoint: .bottom
                )
            }
        } else {
            VisualEffectBackground(material: .popover, blendingMode: .behindWindow)
        }
    }
}

// MARK: - Exact Decimal Money Helpers (Zero Double Money)

enum Money {
    private static let posixLocale = Locale(identifier: "en_US_POSIX")
    private static let brLocale = Locale(identifier: "pt_BR")

    static func parse(_ raw: String?) -> Decimal {
        guard let text = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else {
            return .zero
        }
        return Decimal(string: text, locale: posixLocale) ?? .zero
    }

    static func formatBRL(_ value: Decimal, showSign: Bool = false, showCents: Bool = true) -> String {
        let formatter = NumberFormatter()
        formatter.locale = brLocale
        formatter.numberStyle = .currency
        formatter.currencySymbol = "R$"
        formatter.minimumFractionDigits = showCents ? 2 : 0
        formatter.maximumFractionDigits = showCents ? 2 : 0

        let isNegative = value < .zero
        var absValue = isNegative ? (Decimal.zero - value) : value
        var rounded = Decimal.zero
        NSDecimalRound(&rounded, &absValue, showCents ? 2 : 0, .bankers)

        let number = NSDecimalNumber(decimal: rounded)
        let raw = formatter.string(from: number) ?? "R$ 0,00"
        let formatted = raw
            .replacingOccurrences(of: "\u{00A0}", with: " ")
            .replacingOccurrences(of: "  ", with: " ")
            .trimmingCharacters(in: .whitespaces)
        if isNegative {
            return "-\(formatted)"
        }
        if showSign && rounded > .zero {
            return "+\(formatted)"
        }
        return formatted
    }

    static func barRatio(numerator: Decimal, denominator: Decimal) -> CGFloat {
        guard denominator > .zero, numerator > .zero else { return 0 }
        let num = NSDecimalNumber(decimal: numerator)
        let den = NSDecimalNumber(decimal: denominator)
        let raw = num.dividing(by: den).doubleValue
        if !raw.isFinite { return 0 }
        return CGFloat(min(max(raw, 0), 1))
    }
}

// MARK: - Month Utilities

enum MonthHelper {
    private static let monthNamesPT = [
        "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
        "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
    ]

    static func currentKey() -> String {
        let comps = Calendar.current.dateComponents([.year, .month], from: Date())
        return String(format: "%04d-%02d", comps.year ?? 2026, comps.month ?? 1)
    }

    static func shift(_ key: String, by months: Int) -> String {
        let parts = key.split(separator: "-")
        guard parts.count == 2,
              let year = Int(parts[0]),
              let month = Int(parts[1]) else {
            return currentKey()
        }
        var total = (year * 12 + (month - 1)) + months
        if total < 2000 * 12 { total = 2000 * 12 }
        let newYear = total / 12
        let newMonth = (total % 12) + 1
        return String(format: "%04d-%02d", newYear, newMonth)
    }

    static func label(_ key: String) -> String {
        let parts = key.split(separator: "-")
        guard parts.count == 2,
              let year = Int(parts[0]),
              let month = Int(parts[1]),
              month >= 1 && month <= 12 else {
            return key
        }
        return "\(monthNamesPT[month - 1]) de \(year)"
    }
}

// MARK: - Keychain & LaunchAgent

enum KeychainStore {
    private static let service = "online.palmbook.larfinancebar"
    private static let account = "api_token"

    private static var tokenFileURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/LarFinanceBar/token")
    }

    private static func readFromFile() -> String {
        guard let data = try? Data(contentsOf: tokenFileURL),
              let token = String(data: data, encoding: .utf8) else {
            return ""
        }
        return token.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    @discardableResult
    private static func saveToFile(_ token: String) -> Bool {
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let data = trimmed.data(using: .utf8) else { return false }
        let fm = FileManager.default
        let dir = tokenFileURL.deletingLastPathComponent()
        do {
            try fm.createDirectory(
                at: dir,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
            try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
            try data.write(to: tokenFileURL, options: .atomic)
            try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: tokenFileURL.path)
            return true
        } catch {
            return false
        }
    }

    private static func readFromLegacyKeychain() -> String {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        guard status == errSecSuccess,
              let data = item as? Data,
              let token = String(data: data, encoding: .utf8) else {
            return ""
        }
        return token.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    static func readToken() -> String {
        let stored = readFromFile()
        if !stored.isEmpty {
            return stored
        }
        let legacy = readFromLegacyKeychain()
        if !legacy.isEmpty {
            _ = saveToFile(legacy)
            return legacy
        }
        return ""
    }

    @discardableResult
    static func saveToken(_ token: String) -> Bool {
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return false }
        return saveToFile(trimmed)
    }

    static func deleteToken() {
        try? FileManager.default.removeItem(at: tokenFileURL)
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(query as CFDictionary)
    }
}

enum LaunchAgentManager {
    private static let label = "online.palmbook.larfinancebar"

    private static var plistURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(label).plist")
    }

    static var isEnabled: Bool {
        FileManager.default.fileExists(atPath: plistURL.path)
    }

    static func setEnabled(_ enabled: Bool) {
        let fm = FileManager.default
        if enabled {
            let executable = Bundle.main.executablePath
                ?? FileManager.default.homeDirectoryForCurrentUser
                    .appendingPathComponent("Applications/Lar Finance Bar.app/Contents/MacOS/LarFinanceBar")
                    .path
            let plist: [String: Any] = [
                "Label": label,
                "ProgramArguments": [executable],
                "RunAtLoad": true,
                "KeepAlive": false,
            ]
            try? fm.createDirectory(
                at: plistURL.deletingLastPathComponent(),
                withIntermediateDirectories: true
            )
            if let data = try? PropertyListSerialization.data(
                fromPropertyList: plist,
                format: .xml,
                options: 0
            ) {
                try? data.write(to: plistURL, options: .atomic)
            }
        } else {
            try? fm.removeItem(at: plistURL)
        }
    }
}

// MARK: - API Models & Preferences

enum BarMetric: String, CaseIterable, Identifiable {
    case iconOnly
    case cash
    case surplus
    case remaining
    case cards

    var id: String { rawValue }

    var title: String {
        switch self {
        case .iconOnly: return "Ícone"
        case .cash: return "Em conta"
        case .surplus: return "Sobra"
        case .remaining: return "A pagar"
        case .cards: return "Cartões"
        }
    }
}

enum OwnerFilter: String, CaseIterable, Identifiable {
    case all, selfOwner = "self", spouse, shared

    var id: String { rawValue }

    var label: String {
        switch self {
        case .all: return "Todos"
        case .selfOwner: return "Eu"
        case .spouse: return "Esposa"
        case .shared: return "Casa"
        }
    }
}

struct SummaryResponse: Decodable {
    let month: String
    let monthLabel: String
    let owner: String
    let incomeTotal: String
    let expensesTotal: String
    let paidTotal: String
    let remainingTotal: String
    let surplus: String
    let paidPct: Int
    let paidCount: Int
    let openCount: Int
    let cardsTotal: String
    let expenseRows: [PlanRow]
    let isHistorical: Bool?
    let planningStartMonth: String?
    let ytdBalance: String?
    let ytdSpanLabel: String?
    let ytdMonthsCount: Int?
    let bankBalanceTotal: String?
    let bankAccountsCount: Int?

    enum CodingKeys: String, CodingKey {
        case month
        case monthLabel = "month_label"
        case owner
        case incomeTotal = "income_total"
        case expensesTotal = "expenses_total"
        case paidTotal = "paid_total"
        case remainingTotal = "remaining_total"
        case surplus
        case paidPct = "paid_pct"
        case paidCount = "paid_count"
        case openCount = "open_count"
        case cardsTotal = "cards_total"
        case expenseRows = "expense_rows"
        case isHistorical = "is_historical"
        case planningStartMonth = "planning_start_month"
        case ytdBalance = "ytd_balance"
        case ytdSpanLabel = "ytd_span_label"
        case ytdMonthsCount = "ytd_months_count"
        case bankBalanceTotal = "bank_balance_total"
        case bankAccountsCount = "bank_accounts_count"
    }
}

struct BankAccountRow: Decodable, Identifiable {
    let id: Int
    let bankName: String
    let abbr: String
    let subtypeLabel: String
    let ownerKey: String
    let ownerLabel: String
    let balance: String?
    let isNegative: Bool?
    let updatedLabel: String?

    enum CodingKeys: String, CodingKey {
        case id, abbr, balance
        case bankName = "bank_name"
        case subtypeLabel = "subtype_label"
        case ownerKey = "owner_key"
        case ownerLabel = "owner_label"
        case isNegative = "is_negative"
        case updatedLabel = "updated_label"
    }
}

struct BankBalancesResponse: Decodable {
    let totalBalance: String
    let isNegative: Bool
    let hasSyncedBalance: Bool
    let accountsCount: Int
    let syncedCount: Int
    let lastUpdatedLabel: String?
    let accounts: [BankAccountRow]

    enum CodingKeys: String, CodingKey {
        case accounts
        case totalBalance = "total_balance"
        case isNegative = "is_negative"
        case hasSyncedBalance = "has_synced_balance"
        case accountsCount = "accounts_count"
        case syncedCount = "synced_count"
        case lastUpdatedLabel = "last_updated_label"
    }
}

struct PlanRow: Decodable, Identifiable {
    let id: Int
    let name: String
    let debtType: String
    let owner: String
    let ownerName: String
    let dueDay: Int?
    let dueLabel: String?
    let amount: String
    let isPaid: Bool

    enum CodingKeys: String, CodingKey {
        case id, name, owner, amount
        case debtType = "debt_type"
        case ownerName = "owner_name"
        case dueDay = "due_day"
        case dueLabel = "due_label"
        case isPaid = "is_paid"
    }
}

struct CardsResponse: Decodable {
    let month: String
    let cardsCurrentTotal: String
    let cardsFutureTotal: String
    let cardsCount: Int

    enum CodingKeys: String, CodingKey {
        case month
        case cardsCurrentTotal = "cards_current_total"
        case cardsFutureTotal = "cards_future_total"
        case cardsCount = "cards_count"
    }
}

struct AskResponse: Decodable {
    let reply: String?
    let error: String?
}

struct ErrorResponse: Decodable {
    let error: String?
    let detail: String?
}

// MARK: - AppState

@MainActor
final class AppState: ObservableObject {
    private let defaults = UserDefaults.standard
    private let defaultBaseURL = "https://financeiro.palmbook.online"

    @Published var baseURL: String {
        didSet { defaults.set(baseURL, forKey: "baseURL") }
    }
    @Published var appearanceMode: AppearanceMode {
        didSet {
            defaults.set(appearanceMode.rawValue, forKey: "appearanceMode")
            onAppearanceNeedsUpdate?()
        }
    }
    @Published var barMetric: BarMetric {
        didSet {
            defaults.set(barMetric.rawValue, forKey: "barMetric")
            onStatusBarNeedsUpdate?()
        }
    }
    @Published var privacyMode: Bool {
        didSet {
            defaults.set(privacyMode, forKey: "privacyMode")
            onStatusBarNeedsUpdate?()
        }
    }
    @Published var showOwnerFilter: Bool {
        didSet { defaults.set(showOwnerFilter, forKey: "v2_showOwnerFilter") }
    }
    @Published var showSecondaryCards: Bool {
        didSet { defaults.set(showSecondaryCards, forKey: "v2_showSecondaryCards") }
    }
    @Published var showUpcomingRows: Bool {
        didSet { defaults.set(showUpcomingRows, forKey: "v2_showUpcomingRows") }
    }
    @Published var showQuickAsk: Bool {
        didSet { defaults.set(showQuickAsk, forKey: "v2_showQuickAsk") }
    }
    @Published var showBankBalance: Bool {
        didSet { defaults.set(showBankBalance, forKey: "v2_showBankBalance") }
    }
    @Published var showBankBalanceDetails: Bool = false {
        didSet { onLayoutNeedsUpdate?() }
    }
    @Published var hoveredKey: String? = nil
    @Published var launchAtLogin: Bool {
        didSet { LaunchAgentManager.setEnabled(launchAtLogin) }
    }

    @Published var selectedMonth: String = MonthHelper.currentKey()
    @Published var activeDefaultMonth: String = MonthHelper.currentKey()
    @Published var ownerFilter: OwnerFilter = .all
    @Published var showSettings: Bool = false {
        didSet { onLayoutNeedsUpdate?() }
    }
    @Published var hasToken: Bool = false
    @Published var tokenDraft: String = ""

    @Published var isLoading: Bool = false
    @Published var errorMessage: String?
    @Published var lastUpdated: Date?
    @Published var summary: SummaryResponse?
    @Published var cards: CardsResponse?
    @Published var bankBalances: BankBalancesResponse?

    @Published var askInput: String = ""
    @Published var askReply: String?
    @Published var isAsking: Bool = false
    @Published var togglingItemID: Int?

    var onStatusBarNeedsUpdate: (() -> Void)?
    var onAppearanceNeedsUpdate: (() -> Void)?
    var onLayoutNeedsUpdate: (() -> Void)?
    private var refreshTimer: Timer?
    private var hasUserSelectedMonth: Bool = false
    private var cachedToken: String = ""
    let isPreviewMode: Bool

    init(previewMode: Bool = false) {
        self.isPreviewMode = previewMode
        self.baseURL = defaults.string(forKey: "baseURL") ?? defaultBaseURL
        let rawAppearance = defaults.string(forKey: "appearanceMode") ?? AppearanceMode.system.rawValue
        self.appearanceMode = AppearanceMode(rawValue: rawAppearance) ?? .system
        let rawMetric = defaults.string(forKey: "barMetric") ?? BarMetric.iconOnly.rawValue
        self.barMetric = BarMetric(rawValue: rawMetric) ?? .iconOnly
        self.privacyMode = defaults.bool(forKey: "privacyMode")

        // Minimalist Apple-native defaults (v2 keys so calm defaults apply cleanly)
        self.showOwnerFilter = defaults.object(forKey: "v2_showOwnerFilter") as? Bool ?? false
        self.showSecondaryCards = defaults.object(forKey: "v2_showSecondaryCards") as? Bool ?? true
        self.showUpcomingRows = defaults.object(forKey: "v2_showUpcomingRows") as? Bool ?? true
        self.showQuickAsk = defaults.object(forKey: "v2_showQuickAsk") as? Bool ?? false
        self.showBankBalance = defaults.object(forKey: "v2_showBankBalance") as? Bool ?? true
        self.launchAtLogin = previewMode ? false : LaunchAgentManager.isEnabled

        if previewMode {
            self.hasToken = true
            self.selectedMonth = "2027-01"
            self.lastUpdated = Date()
            self.showOwnerFilter = false
            self.showSecondaryCards = true
            self.showUpcomingRows = true
            self.showQuickAsk = false
            self.summary = SummaryResponse(
                month: "2027-01",
                monthLabel: "Janeiro de 2027",
                owner: "all",
                incomeTotal: "11870.00",
                expensesTotal: "11245.50",
                paidTotal: "4280.00",
                remainingTotal: "6965.50",
                surplus: "624.50",
                paidPct: 38,
                paidCount: 5,
                openCount: 11,
                cardsTotal: "5856.55",
                expenseRows: [
                    PlanRow(id: 1, name: "Luz", debtType: "fixed", owner: "shared", ownerName: "Conjunto", dueDay: 6, dueLabel: "Dia 06", amount: "650.00", isPaid: false),
                    PlanRow(id: 2, name: "MacBook", debtType: "installment", owner: "shared", ownerName: "Conjunto", dueDay: 8, dueLabel: "Dia 08", amount: "1200.00", isPaid: false),
                    PlanRow(id: 3, name: "Nubank (gold)", debtType: "card", owner: "self", ownerName: "Eu", dueDay: 11, dueLabel: "Dia 11", amount: "3925.52", isPaid: false),
                ],
                isHistorical: false,
                planningStartMonth: "2027-01",
                ytdBalance: "624.50",
                ytdSpanLabel: "Jan/27",
                ytdMonthsCount: 1,
                bankBalanceTotal: "4280.35",
                bankAccountsCount: 4
            )
            self.bankBalances = BankBalancesResponse(
                totalBalance: "4280.35",
                isNegative: false,
                hasSyncedBalance: true,
                accountsCount: 4,
                syncedCount: 4,
                lastUpdatedLabel: "25/12 às 12h40",
                accounts: [
                    BankAccountRow(id: 1, bankName: "Nubank", abbr: "NU", subtypeLabel: "Conta corrente", ownerKey: "self", ownerLabel: "Eu", balance: "1840.20", isNegative: false, updatedLabel: "25/12 às 12h40"),
                    BankAccountRow(id: 2, bankName: "Inter", abbr: "IN", subtypeLabel: "Poupança", ownerKey: "self", ownerLabel: "Eu", balance: "1500.00", isNegative: false, updatedLabel: "25/12 às 12h40"),
                    BankAccountRow(id: 3, bankName: "Itaú", abbr: "IT", subtypeLabel: "Conta corrente", ownerKey: "self", ownerLabel: "Eu", balance: "640.15", isNegative: false, updatedLabel: "25/12 às 12h40"),
                    BankAccountRow(id: 4, bankName: "Mercado Pago", abbr: "MP", subtypeLabel: "Conta corrente", ownerKey: "self", ownerLabel: "Eu", balance: "300.00", isNegative: false, updatedLabel: "25/12 às 12h40"),
                ]
            )
            self.cards = CardsResponse(
                month: "2027-01",
                cardsCurrentTotal: "5856.55",
                cardsFutureTotal: "11483.45",
                cardsCount: 6
            )
        } else {
            self.cachedToken = KeychainStore.readToken()
            self.hasToken = !self.cachedToken.isEmpty
            startAutoRefresh()
        }
    }

    func persistVisibility() {
        defaults.set(showOwnerFilter, forKey: "v2_showOwnerFilter")
        defaults.set(showSecondaryCards, forKey: "v2_showSecondaryCards")
        defaults.set(showUpcomingRows, forKey: "v2_showUpcomingRows")
        defaults.set(showQuickAsk, forKey: "v2_showQuickAsk")
    }

    var cleanBaseURL: String {
        var trimmed = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        while trimmed.hasSuffix("/") { trimmed.removeLast() }
        return trimmed.isEmpty ? defaultBaseURL : trimmed
    }

    var statusBarTitle: String {
        guard hasToken, barMetric != .iconOnly else { return "" }
        if privacyMode { return "R$ ••••" }
        guard let summary else { return "" }
        switch barMetric {
        case .iconOnly:
            return ""
        case .cash:
            guard let raw = bankBalances?.hasSyncedBalance == true ? bankBalances?.totalBalance : summary.bankBalanceTotal else {
                return ""
            }
            return Money.formatBRL(Money.parse(raw), showSign: false, showCents: false)
        case .surplus:
            return Money.formatBRL(Money.parse(summary.surplus), showSign: true, showCents: false)
        case .remaining:
            return Money.formatBRL(Money.parse(summary.remainingTotal), showSign: false, showCents: false)
        case .cards:
            let raw = cards?.cardsCurrentTotal ?? summary.cardsTotal
            return Money.formatBRL(Money.parse(raw), showSign: false, showCents: false)
        }
    }

    func displayMoney(_ value: Decimal, showSign: Bool = false) -> String {
        privacyMode ? "R$ ••••" : Money.formatBRL(value, showSign: showSign)
    }

    var syncCaption: String {
        guard let lastUpdated else { return "—" }
        let df = DateFormatter()
        df.locale = Locale(identifier: "pt_BR")
        df.dateFormat = "HH:mm"
        return df.string(from: lastUpdated)
    }

    var upcomingUnpaidRows: [PlanRow] {
        guard let rows = summary?.expenseRows else { return [] }
        return rows
            .filter { !$0.isPaid }
            .sorted { ($0.dueDay ?? 99) < ($1.dueDay ?? 99) }
            .prefix(3)
            .map { $0 }
    }

    func startAutoRefresh() {
        refreshTimer?.invalidate()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: 300, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self, self.hasToken else { return }
                await self.refresh()
            }
        }
    }

    func refreshIfStale() async {
        guard hasToken, !isPreviewMode else { return }
        if let lastUpdated, Date().timeIntervalSince(lastUpdated) < 5 {
            return
        }
        await refresh()
    }

    func shiftMonth(by delta: Int) {
        hasUserSelectedMonth = true
        selectedMonth = MonthHelper.shift(selectedMonth, by: delta)
        Task { await refresh() }
    }

    func goToCurrentMonth() {
        hasUserSelectedMonth = false
        selectedMonth = activeDefaultMonth
        Task { await refresh() }
    }

    func setOwner(_ filter: OwnerFilter) {
        ownerFilter = filter
        Task { await refresh() }
    }

    func saveCredentialsAndConnect() async {
        let candidate = tokenDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        let activeToken = candidate.isEmpty ? cachedToken : candidate
        guard !activeToken.isEmpty else {
            errorMessage = "Cole o LAR_FINANCE_API_TOKEN."
            return
        }
        if !candidate.isEmpty {
            _ = KeychainStore.saveToken(activeToken)
            cachedToken = activeToken
            tokenDraft = ""
        }
        hasToken = true
        errorMessage = nil
        await refresh()
        if errorMessage == nil {
            showSettings = false
        }
    }

    func disconnectToken() {
        KeychainStore.deleteToken()
        cachedToken = ""
        hasToken = false
        summary = nil
        cards = nil
        bankBalances = nil
        askReply = nil
        errorMessage = nil
        showSettings = false
        onStatusBarNeedsUpdate?()
    }

    private func authorizedRequest(path: String, method: String = "GET", body: Data? = nil) throws -> URLRequest {
        guard let url = URL(string: "\(cleanBaseURL)\(path)") else {
            throw URLError(.badURL)
        }
        let token = cachedToken
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.timeoutInterval = 15
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let body {
            req.httpBody = body
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        return req
    }

    func refresh() async {
        guard hasToken, !isPreviewMode else { return }
        isLoading = true
        errorMessage = nil
        defer {
            isLoading = false
            onStatusBarNeedsUpdate?()
            onLayoutNeedsUpdate?()
        }

        let owner = ownerFilter.rawValue
        let monthQuery = hasUserSelectedMonth ? "mes=\(selectedMonth)&" : ""

        do {
            let sumReq = try authorizedRequest(path: "/api/planner/summary/?\(monthQuery)owner=\(owner)")
            let sumDataTuple = try await URLSession.shared.data(for: sumReq)
            let (sumData, sumResp) = sumDataTuple

            if let http = sumResp as? HTTPURLResponse, http.statusCode != 200 {
                if http.statusCode == 401 || http.statusCode == 403 {
                    errorMessage = "Token inválido. Confira em Preferências."
                } else {
                    let parsed = try? JSONDecoder().decode(ErrorResponse.self, from: sumData)
                    errorMessage = parsed?.error ?? parsed?.detail ?? "Erro HTTP \(http.statusCode)."
                }
                return
            }

            let decoder = JSONDecoder()
            let decodedSummary = try decoder.decode(SummaryResponse.self, from: sumData)
            self.summary = decodedSummary
            if !hasUserSelectedMonth {
                self.selectedMonth = decodedSummary.month
                self.activeDefaultMonth = decodedSummary.month
            }

            let cardsReq = try authorizedRequest(path: "/api/planner/cards/?mes=\(decodedSummary.month)&owner=\(owner)")
            let (cardsData, cardsResp) = try await URLSession.shared.data(for: cardsReq)
            if let http = cardsResp as? HTTPURLResponse, http.statusCode == 200 {
                self.cards = try? decoder.decode(CardsResponse.self, from: cardsData)
            }
            if let balReq = try? authorizedRequest(path: "/api/planner/balances/?owner=\(owner)"),
               let (balData, balResp) = try? await URLSession.shared.data(for: balReq),
               let http = balResp as? HTTPURLResponse, http.statusCode == 200 {
                self.bankBalances = try? decoder.decode(BankBalancesResponse.self, from: balData)
            }
            self.lastUpdated = Date()
        } catch {
            errorMessage = "Sem conexão com o servidor."
        }
    }

    func markPaid(_ row: PlanRow) async {
        guard !isPreviewMode else { return }
        togglingItemID = row.id
        defer { togglingItemID = nil }
        do {
            let body = try JSONSerialization.data(withJSONObject: ["is_paid": !row.isPaid])
            let req = try authorizedRequest(
                path: "/api/planner/entries/\(row.id)/\(selectedMonth)/paid/",
                method: "POST",
                body: body
            )
            let (_, resp) = try await URLSession.shared.data(for: req)
            if let http = resp as? HTTPURLResponse, http.statusCode == 200 {
                await refresh()
            } else {
                errorMessage = "Não foi possível atualizar \(row.name)."
            }
        } catch {
            errorMessage = "Falha ao atualizar \(row.name)."
        }
    }

    func sendAsk() async {
        let prompt = askInput.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !prompt.isEmpty, !isPreviewMode else { return }
        isAsking = true
        askReply = nil
        errorMessage = nil
        defer { isAsking = false }

        do {
            let body = try JSONSerialization.data(withJSONObject: [
                "message": prompt,
                "month": selectedMonth,
            ])
            let req = try authorizedRequest(path: "/api/planner/ask/", method: "POST", body: body)
            let (data, resp) = try await URLSession.shared.data(for: req)
            let parsed = try? JSONDecoder().decode(AskResponse.self, from: data)
            if let http = resp as? HTTPURLResponse, http.statusCode == 200 {
                askReply = parsed?.reply ?? "Feito."
                askInput = ""
                await refresh()
            } else {
                errorMessage = parsed?.error ?? "Não foi possível consultar."
            }
        } catch {
            errorMessage = "Erro de conexão."
        }
    }

    func openPortal(subpath: String = "/plano/") {
        let path = "\(cleanBaseURL)\(subpath)?mes=\(selectedMonth)&owner=\(ownerFilter.rawValue)"
        guard let url = URL(string: path) else { return }
        let chromeApp = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Applications/Chrome Apps.localized/Lar Finance.app")
        if FileManager.default.fileExists(atPath: chromeApp.path) {
            NSWorkspace.shared.open(
                [url],
                withApplicationAt: chromeApp,
                configuration: NSWorkspace.OpenConfiguration()
            ) { _, err in
                if err != nil {
                    DispatchQueue.main.async { NSWorkspace.shared.open(url) }
                }
            }
        } else {
            NSWorkspace.shared.open(url)
        }
    }
}

// MARK: - Subtle Minimal Brand Mark

struct MinimalMarkView: View {
    var size: CGFloat = 16

    var body: some View {
        Canvas { ctx, sz in
            let s = sz.width / 32.0
            var roof = Path()
            roof.move(to: CGPoint(x: 4 * s, y: 14.5 * s))
            roof.addLine(to: CGPoint(x: 16 * s, y: 5.5 * s))
            roof.addLine(to: CGPoint(x: 28 * s, y: 14.5 * s))
            ctx.stroke(roof, with: .color(.primary.opacity(0.85)), style: StrokeStyle(lineWidth: 2.8 * s, lineCap: .round, lineJoin: .round))

            var lShape = Path()
            lShape.move(to: CGPoint(x: 11.2 * s, y: 14.2 * s))
            lShape.addLine(to: CGPoint(x: 11.2 * s, y: 25 * s))
            lShape.addLine(to: CGPoint(x: 22.8 * s, y: 25 * s))
            ctx.stroke(lShape, with: .color(Palette.bronze), style: StrokeStyle(lineWidth: 3.1 * s, lineCap: .round, lineJoin: .round))
        }
        .frame(width: size, height: size)
    }
}

// MARK: - Native Hover Controls

struct ToolbarIconButton: View {
    let symbol: String
    let help: String
    var hoverID: String = ""
    var active: Bool = false
    var disabled: Bool = false
    @ObservedObject var state: AppState
    let action: () -> Void

    private var hovered: Bool { !hoverID.isEmpty && state.hoveredKey == hoverID }

    var body: some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 11.5, weight: .regular))
                .foregroundColor(active ? Palette.bronze : (hovered ? .primary : .secondary))
                .frame(width: 24, height: 24)
                .background(
                    Circle()
                        .fill(active ? Palette.bronze.opacity(0.12) : (hovered ? Palette.washHover : Color.clear))
                )
        }
        .buttonStyle(.plain)
        .onHover { isIn in
            if isIn { state.hoveredKey = hoverID } else if state.hoveredKey == hoverID { state.hoveredKey = nil }
        }
        .help(help)
        .disabled(disabled)
        .opacity(disabled ? 0.45 : 1)
    }
}

struct MenuRowButton: View {
    let title: String
    var hoverID: String = ""
    var trailingSymbol: String? = nil
    var tintBronze: Bool = false
    @ObservedObject var state: AppState
    let action: () -> Void

    private var hovered: Bool { !hoverID.isEmpty && state.hoveredKey == hoverID }

    var body: some View {
        Button(action: action) {
            HStack(spacing: 6) {
                Text(title)
                    .font(.system(size: 12.5, weight: tintBronze ? .medium : .regular))
                    .foregroundColor(tintBronze ? Palette.bronze : .primary)
                Spacer()
                if let trailingSymbol {
                    Image(systemName: trailingSymbol)
                        .font(.system(size: 10, weight: .medium))
                        .foregroundColor(.secondary)
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 6.5)
            .background(
                RoundedRectangle(cornerRadius: 7)
                    .fill(hovered ? Palette.washHover : Color.clear)
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { isIn in
            if isIn { state.hoveredKey = hoverID } else if state.hoveredKey == hoverID { state.hoveredKey = nil }
        }
    }
}

struct QuietPillLink: View {
    let title: String
    var hoverID: String = ""
    @ObservedObject var state: AppState
    let action: () -> Void

    private var hovered: Bool { !hoverID.isEmpty && state.hoveredKey == hoverID }

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 11.5, weight: .medium))
                .foregroundColor(hovered ? .primary : .secondary)
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background(
                    RoundedRectangle(cornerRadius: 6)
                        .fill(hovered ? Palette.washHover : Color.clear)
                )
        }
        .buttonStyle(.plain)
        .onHover { isIn in
            if isIn { state.hoveredKey = hoverID } else if state.hoveredKey == hoverID { state.hoveredKey = nil }
        }
    }
}

// MARK: - Root Popover View

struct PopoverRootView: View {
    @ObservedObject var state: AppState
    var previewScheme: ColorScheme? = nil

    var body: some View {
        VStack(spacing: 0) {
            TopChromeView(state: state)
                .padding(.horizontal, 16)
                .padding(.top, 13)
                .padding(.bottom, 6)

            if !state.hasToken {
                Divider().overlay(Palette.hairline).padding(.top, 4)
                OnboardingView(state: state)
                    .padding(16)
            } else if state.showSettings {
                Divider().overlay(Palette.hairline).padding(.top, 4)
                SettingsView(state: state)
                    .padding(16)
            } else {
                DashboardView(state: state)
            }
        }
        .frame(width: 308)
        .fixedSize(horizontal: false, vertical: true)
        .background(PopoverSurface(previewStyle: previewScheme))
    }
}

struct TopChromeView: View {
    @ObservedObject var state: AppState

    var body: some View {
        HStack(spacing: 7) {
            MinimalMarkView(size: 15)
            Text("Lar Finance")
                .font(.system(size: 12, weight: .semibold))
                .foregroundColor(.primary)

            if state.hasToken && state.lastUpdated != nil {
                Text("· \(state.syncCaption)")
                    .font(.system(size: 10.5))
                    .foregroundColor(.secondary.opacity(0.8))
                    .monospacedDigit()
            }

            Spacer()

            if state.hasToken {
                HStack(spacing: 1) {
                    ToolbarIconButton(
                        symbol: state.privacyMode ? "eye.slash" : "eye",
                        help: state.privacyMode ? "Mostrar valores" : "Ocultar valores",
                        hoverID: "eye",
                        state: state
                    ) {
                        state.privacyMode.toggle()
                    }
                    ToolbarIconButton(
                        symbol: "arrow.clockwise",
                        help: "Atualizar",
                        hoverID: "refresh",
                        disabled: state.isLoading,
                        state: state
                    ) {
                        Task { await state.refresh() }
                    }
                    ToolbarIconButton(
                        symbol: state.showSettings ? "xmark" : "gearshape",
                        help: state.showSettings ? "Fechar preferências" : "Preferências",
                        hoverID: "gear",
                        active: state.showSettings,
                        state: state
                    ) {
                        state.showSettings.toggle()
                    }
                }
            }
        }
    }
}

// MARK: - Calm, Unboxed Dashboard

struct DashboardView: View {
    @ObservedObject var state: AppState

    var body: some View {
        VStack(spacing: 0) {
            MonthNavView(state: state)
                .padding(.horizontal, 14)
                .padding(.top, 4)
                .padding(.bottom, 10)

            if state.showOwnerFilter {
                MinimalSegment(
                    items: OwnerFilter.allCases.map { ($0.rawValue, $0.label) },
                    selection: state.ownerFilter.rawValue
                ) { raw in
                    if let f = OwnerFilter(rawValue: raw) { state.setOwner(f) }
                }
                .padding(.horizontal, 16)
                .padding(.bottom, 12)
            }

            if let error = state.errorMessage {
                HStack(spacing: 6) {
                    Circle().fill(Palette.terracotta).frame(width: 5, height: 5)
                    Text(error)
                        .font(.system(size: 11))
                        .foregroundColor(.secondary)
                        .lineLimit(2)
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 16)
                .padding(.bottom, 10)
            }

            EditorialHeroView(state: state)
                .padding(.horizontal, 16)
                .padding(.top, 2)
                .padding(.bottom, 16)

            if state.showBankBalance,
               (state.bankBalances != nil || state.summary?.bankBalanceTotal != nil || (state.summary?.bankAccountsCount ?? 0) > 0) {
                Divider().overlay(Palette.hairline).padding(.horizontal, 16)
                BankBalanceStripView(
                    state: state,
                    balances: state.bankBalances,
                    fallbackTotal: state.summary?.bankBalanceTotal,
                    fallbackCount: state.summary?.bankAccountsCount
                )
                .padding(.horizontal, 8)
                .padding(.vertical, 8)
            }

            if state.showSecondaryCards {
                Divider().overlay(Palette.hairline).padding(.horizontal, 16)
                SplitMetricsView(state: state)
                    .padding(.horizontal, 16)
                    .padding(.vertical, 13)
            }

            if state.showUpcomingRows && !state.upcomingUnpaidRows.isEmpty {
                Divider().overlay(Palette.hairline).padding(.horizontal, 16)
                UpcomingListView(state: state)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 10)
            }

            if state.showQuickAsk {
                Divider().overlay(Palette.hairline).padding(.horizontal, 16)
                QuickAskMinimalView(state: state)
                    .padding(.horizontal, 16)
                    .padding(.vertical, 10)
            }

            Divider().overlay(Palette.hairline)

            VStack(spacing: 2) {
                MenuRowButton(
                    title: "Abrir Lar Finance",
                    hoverID: "open-app",
                    trailingSymbol: "arrow.up.right",
                    tintBronze: true,
                    state: state
                ) {
                    state.openPortal(subpath: "/plano/")
                }

                HStack(spacing: 4) {
                    QuietPillLink(title: "Faturas", hoverID: "link-faturas", state: state) { state.openPortal(subpath: "/plano/faturas/") }
                    Text("·").font(.system(size: 11)).foregroundColor(.secondary.opacity(0.4))
                    QuietPillLink(title: "Categorias", hoverID: "link-categorias", state: state) { state.openPortal(subpath: "/plano/categorias/") }
                    Spacer()
                }
                .padding(.horizontal, 2)
                .padding(.top, 1)
            }
            .padding(.horizontal, 6)
            .padding(.top, 6)
            .padding(.bottom, 8)
        }
    }
}

struct MonthNavView: View {
    @ObservedObject var state: AppState

    private var isCurrent: Bool {
        state.selectedMonth == state.activeDefaultMonth
    }

    private var leftHover: Bool { state.hoveredKey == "month-prev" }
    private var rightHover: Bool { state.hoveredKey == "month-next" }

    var body: some View {
        HStack(spacing: 6) {
            Button { state.shiftMonth(by: -1) } label: {
                Image(systemName: "chevron.left")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundColor(leftHover ? .primary : .secondary)
                    .frame(width: 24, height: 24)
                    .background(Circle().fill(leftHover ? Palette.washHover : Color.clear))
            }
            .buttonStyle(.plain)
            .onHover { isIn in
                if isIn { state.hoveredKey = "month-prev" } else if state.hoveredKey == "month-prev" { state.hoveredKey = nil }
            }
            .help("Mês anterior")

            Spacer()

            HStack(spacing: 6) {
                Button { state.goToCurrentMonth() } label: {
                    Text(MonthHelper.label(state.selectedMonth))
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundColor(.primary)
                }
                .buttonStyle(.plain)

                if state.summary?.isHistorical == true {
                    Text("Histórico")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundColor(Palette.bronze)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(Capsule().fill(Palette.bronze.opacity(0.14)))
                } else if !isCurrent {
                    Button { state.goToCurrentMonth() } label: {
                        Text("Atual")
                            .font(.system(size: 10, weight: .medium))
                            .foregroundColor(Palette.bronze)
                    }
                    .buttonStyle(.plain)
                }
            }

            Spacer()

            Button { state.shiftMonth(by: 1) } label: {
                Image(systemName: "chevron.right")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundColor(rightHover ? .primary : .secondary)
                    .frame(width: 24, height: 24)
                    .background(Circle().fill(rightHover ? Palette.washHover : Color.clear))
            }
            .buttonStyle(.plain)
            .onHover { isIn in
                if isIn { state.hoveredKey = "month-next" } else if state.hoveredKey == "month-next" { state.hoveredKey = nil }
            }
            .help("Próximo mês")
        }
    }
}

struct EditorialHeroView: View {
    @ObservedObject var state: AppState

    var body: some View {
        let income = Money.parse(state.summary?.incomeTotal)
        let expenses = Money.parse(state.summary?.expensesTotal)
        let surplus = Money.parse(state.summary?.surplus)
        let isPositive = surplus >= .zero
        let scaleMax = max(income, expenses)
        let expenseRatio = Money.barRatio(numerator: expenses, denominator: scaleMax)

        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Text("Sobra prevista")
                    .font(.system(size: 11))
                    .foregroundColor(.secondary)
                Spacer()
                if state.summary != nil {
                    HStack(spacing: 5) {
                        Circle()
                            .fill(isPositive ? Palette.emerald : Palette.terracotta)
                            .frame(width: 5.5, height: 5.5)
                        Text(isPositive ? "No azul" : "No vermelho")
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundColor(isPositive ? Palette.emerald : Palette.terracotta)
                    }
                }
            }

            if state.summary != nil {
                Text(state.displayMoney(surplus, showSign: true))
                    .font(.system(size: 30, weight: .semibold, design: .rounded))
                    .monospacedDigit()
                    .tracking(-0.7)
                    .foregroundColor(isPositive ? Palette.emerald : Palette.terracotta)
                    .lineLimit(1)
                    .minimumScaleFactor(0.75)
            } else {
                Text(state.isLoading ? "Carregando…" : "—")
                    .font(.system(size: 26, weight: .medium))
                    .foregroundColor(.secondary)
            }

            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule().fill(Palette.track)
                    Capsule()
                        .fill(isPositive ? Palette.emerald : Palette.terracotta)
                        .frame(width: max(geo.size.width * expenseRatio, 3))
                }
            }
            .frame(height: 3)
            .padding(.top, 2)

            HStack {
                HStack(spacing: 3) {
                    Text("Entradas").foregroundColor(.secondary)
                    Text(state.displayMoney(income)).foregroundColor(.primary.opacity(0.85))
                }
                Spacer()
                HStack(spacing: 3) {
                    Text("Saídas").foregroundColor(.secondary)
                    Text(state.displayMoney(expenses)).foregroundColor(.primary.opacity(0.85))
                }
            }
            .font(.system(size: 10.5))
            .monospacedDigit()
            .padding(.top, 1)

            if state.summary?.isHistorical != true,
               let ytdRaw = state.summary?.ytdBalance,
               let ytdLabel = state.summary?.ytdSpanLabel,
               !ytdLabel.isEmpty {
                let ytdVal = Money.parse(ytdRaw)
                HStack {
                    Text("Acumulado \(ytdLabel)")
                        .foregroundColor(.secondary)
                    Spacer()
                    Text(state.displayMoney(ytdVal, showSign: true))
                        .fontWeight(.medium)
                        .foregroundColor(ytdVal >= .zero ? Palette.emerald : Palette.terracotta)
                }
                .font(.system(size: 10.5))
                .monospacedDigit()
                .padding(.top, 2)
            }
        }
    }
}

struct BankBalanceStripView: View {
    @ObservedObject var state: AppState
    let balances: BankBalancesResponse?
    let fallbackTotal: String?
    let fallbackCount: Int?

    private var hasSynced: Bool {
        if balances?.hasSyncedBalance == true { return true }
        return fallbackTotal != nil
    }

    private var canExpand: Bool {
        guard let balances else { return false }
        return balances.hasSyncedBalance && !balances.accounts.isEmpty
    }

    private var hasMultipleOwners: Bool {
        guard let balances else { return false }
        return Set(balances.accounts.map(\.ownerKey)).count > 1
    }

    private var displayCount: Int {
        balances?.accountsCount ?? fallbackCount ?? 0
    }

    private var totalValue: Decimal {
        if let balances, balances.hasSyncedBalance {
            return Money.parse(balances.totalBalance)
        }
        return Money.parse(fallbackTotal)
    }

    private var hovered: Bool { state.hoveredKey == "bank-balance-toggle" }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            if hasSynced {
                Button {
                    guard canExpand else { return }
                    state.showBankBalanceDetails.toggle()
                } label: {
                    HStack(spacing: 6) {
                        if canExpand {
                            Image(systemName: state.showBankBalanceDetails ? "chevron.down" : "chevron.right")
                                .font(.system(size: 9.5, weight: .semibold))
                                .foregroundColor(.secondary)
                                .frame(width: 10)
                        }
                        Text("Em conta")
                            .font(.system(size: 11.5, weight: .medium))
                            .foregroundColor(.secondary)
                        if displayCount > 0 {
                            Text("· \(displayCount)")
                                .font(.system(size: 10.5))
                                .foregroundColor(.secondary.opacity(0.75))
                                .monospacedDigit()
                        }
                        Spacer()
                        Text(state.displayMoney(totalValue))
                            .font(.system(size: 12.5, weight: .semibold, design: .rounded))
                            .monospacedDigit()
                            .foregroundColor(totalValue < .zero ? Palette.terracotta : Palette.emerald)
                    }
                    .padding(.horizontal, 8)
                    .padding(.vertical, 5)
                    .background(
                        RoundedRectangle(cornerRadius: 7)
                            .fill((canExpand && hovered) ? Palette.wash : Color.clear)
                    )
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .onHover { isIn in
                    if isIn { state.hoveredKey = "bank-balance-toggle" }
                    else if state.hoveredKey == "bank-balance-toggle" { state.hoveredKey = nil }
                }

                if state.showBankBalanceDetails, let balances {
                    VStack(spacing: 2) {
                        ForEach(balances.accounts) { acc in
                            let accVal = Money.parse(acc.balance)
                            let typePart = acc.subtypeLabel == "Poupança" ? "Poupança" : "Corrente"
                            let subtitle = hasMultipleOwners ? "\(typePart) · \(acc.ownerLabel)" : typePart
                            HStack(spacing: 6) {
                                Text(acc.bankName)
                                    .font(.system(size: 11))
                                    .foregroundColor(.primary.opacity(0.88))
                                    .lineLimit(1)
                                Text("· \(subtitle)")
                                    .font(.system(size: 10))
                                    .foregroundColor(.secondary)
                                    .lineLimit(1)
                                Spacer(minLength: 4)
                                Text(acc.balance != nil ? state.displayMoney(accVal) : "—")
                                    .font(.system(size: 11, weight: .medium))
                                    .monospacedDigit()
                                    .foregroundColor(accVal < .zero ? Palette.terracotta : .primary.opacity(0.88))
                            }
                            .padding(.horizontal, 12)
                            .padding(.vertical, 2.5)
                        }
                    }
                    .padding(.bottom, 3)
                }
            } else {
                HStack(spacing: 6) {
                    Text("Em conta")
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundColor(.secondary)
                    Spacer()
                    Button {
                        state.openPortal(subpath: "/plano/")
                    } label: {
                        Text("Sincronizar ↗")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundColor(Palette.bronze)
                    }
                    .buttonStyle(.plain)
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 5)
            }
        }
    }
}

struct SplitMetricsView: View {
    @ObservedObject var state: AppState

    var body: some View {
        let remaining = Money.parse(state.summary?.remainingTotal)
        let paidPct = state.summary?.paidPct ?? 0
        let openCount = state.summary?.openCount ?? 0

        let cardsTotal = Money.parse(state.cards?.cardsCurrentTotal ?? state.summary?.cardsTotal)
        let cardsCount = state.cards?.cardsCount ?? 0
        let futureTotal = Money.parse(state.cards?.cardsFutureTotal)

        HStack(spacing: 14) {
            VStack(alignment: .leading, spacing: 3) {
                Text("Falta pagar")
                    .font(.system(size: 10.5))
                    .foregroundColor(.secondary)
                Text(state.displayMoney(remaining))
                    .font(.system(size: 15, weight: .semibold, design: .rounded))
                    .monospacedDigit()
                    .foregroundColor(.primary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
                Text(openCount == 1 ? "1 aberta · \(paidPct)%" : "\(openCount) abertas · \(paidPct)%")
                    .font(.system(size: 10))
                    .foregroundColor(.secondary.opacity(0.85))
                    .monospacedDigit()
            }
            .frame(maxWidth: .infinity, alignment: .leading)

            Rectangle()
                .fill(Palette.hairline)
                .frame(width: 1, height: 38)

            VStack(alignment: .leading, spacing: 3) {
                Text("Cartões")
                    .font(.system(size: 10.5))
                    .foregroundColor(.secondary)
                Text(state.displayMoney(cardsTotal))
                    .font(.system(size: 15, weight: .semibold, design: .rounded))
                    .monospacedDigit()
                    .foregroundColor(.primary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
                Text(
                    futureTotal > .zero
                        ? "Futuro \(state.displayMoney(futureTotal))"
                        : "\(cardsCount) cartões"
                )
                .font(.system(size: 10))
                .foregroundColor(.secondary.opacity(0.85))
                .monospacedDigit()
                .lineLimit(1)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

struct UpcomingListView: View {
    @ObservedObject var state: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text("Próximos vencimentos")
                .font(.system(size: 10.5, weight: .medium))
                .foregroundColor(.secondary)
                .padding(.horizontal, 8)
                .padding(.bottom, 3)

            ForEach(state.upcomingUnpaidRows) { row in
                UpcomingRow(
                    row: row,
                    amountText: state.displayMoney(Money.parse(row.amount)),
                    isToggling: state.togglingItemID == row.id,
                    state: state
                ) {
                    Task { await state.markPaid(row) }
                }
            }
        }
    }
}

struct UpcomingRow: View {
    let row: PlanRow
    let amountText: String
    let isToggling: Bool
    @ObservedObject var state: AppState
    let onToggle: () -> Void

    private var hoverID: String { "row-\(row.id)" }
    private var hovered: Bool { state.hoveredKey == hoverID }

    var body: some View {
        HStack(spacing: 8) {
            Button(action: onToggle) {
                Image(systemName: isToggling ? "ellipsis.circle" : (hovered ? "checkmark.circle" : "circle"))
                    .font(.system(size: 12.5))
                    .foregroundColor(hovered ? Palette.emerald : .secondary.opacity(0.55))
            }
            .buttonStyle(.plain)
            .help("Marcar como pago")

            Text(row.dueLabel ?? "—")
                .font(.system(size: 10.5))
                .monospacedDigit()
                .foregroundColor(.secondary)
                .frame(width: 36, alignment: .leading)

            Text(row.name)
                .font(.system(size: 12))
                .foregroundColor(.primary)
                .lineLimit(1)

            Spacer(minLength: 4)

            Text(amountText)
                .font(.system(size: 12, weight: .medium))
                .monospacedDigit()
                .foregroundColor(.primary.opacity(0.9))
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 5.5)
        .background(
            RoundedRectangle(cornerRadius: 7)
                .fill(hovered ? Palette.wash : Color.clear)
        )
        .onHover { isIn in
            if isIn { state.hoveredKey = hoverID } else if state.hoveredKey == hoverID { state.hoveredKey = nil }
        }
    }
}

struct QuickAskMinimalView: View {
    @ObservedObject var state: AppState

    var body: some View {
        VStack(spacing: 6) {
            HStack(spacing: 6) {
                if state.isPreviewMode {
                    Text("Perguntar ou lançar…")
                        .font(.system(size: 11.5))
                        .foregroundColor(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                } else {
                    TextField("Perguntar ou lançar…", text: $state.askInput)
                        .textFieldStyle(.plain)
                        .font(.system(size: 11.5))
                        .onSubmit { Task { await state.sendAsk() } }
                }

                Button { Task { await state.sendAsk() } } label: {
                    Image(systemName: state.isAsking ? "ellipsis" : "arrow.up.circle.fill")
                        .font(.system(size: 17))
                        .foregroundColor(Palette.bronze)
                }
                .buttonStyle(.plain)
                .disabled(state.isAsking || state.askInput.trimmingCharacters(in: .whitespaces).isEmpty)
                .opacity(state.askInput.trimmingCharacters(in: .whitespaces).isEmpty ? 0.35 : 1)
            }
            .padding(.horizontal, 9)
            .padding(.vertical, 5)
            .background(RoundedRectangle(cornerRadius: 8).fill(Palette.wash))

            if let reply = state.askReply {
                HStack(alignment: .top, spacing: 6) {
                    Text(reply)
                        .font(.system(size: 11))
                        .foregroundColor(.primary)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 4)
                    Button { state.askReply = nil } label: {
                        Image(systemName: "xmark")
                            .font(.system(size: 9, weight: .semibold))
                            .foregroundColor(.secondary)
                    }
                    .buttonStyle(.plain)
                }
                .padding(8)
                .background(RoundedRectangle(cornerRadius: 8).fill(Palette.wash))
            }
        }
    }
}

// MARK: - Minimal Segmented Control

struct MinimalSegment: View {
    let items: [(String, String)]
    let selection: String
    let onSelect: (String) -> Void

    var body: some View {
        HStack(spacing: 2) {
            ForEach(items, id: \.0) { value, label in
                let active = selection == value
                Button { onSelect(value) } label: {
                    Text(label)
                        .font(.system(size: 10.5, weight: active ? .semibold : .regular))
                        .foregroundColor(active ? .primary : .secondary)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 4.5)
                        .background(
                            RoundedRectangle(cornerRadius: 6)
                                .fill(active ? Color.primary.opacity(0.11) : Color.clear)
                        )
                }
                .buttonStyle(.plain)
            }
        }
        .padding(2)
        .background(RoundedRectangle(cornerRadius: 8).fill(Palette.wash))
    }
}

// MARK: - Settings & Onboarding

struct SettingsView: View {
    @ObservedObject var state: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 5) {
                Text("Aparência")
                    .font(.system(size: 10.5, weight: .medium))
                    .foregroundColor(.secondary)
                MinimalSegment(
                    items: AppearanceMode.allCases.map { ($0.rawValue, $0.title) },
                    selection: state.appearanceMode.rawValue
                ) { raw in
                    if let mode = AppearanceMode(rawValue: raw) { state.appearanceMode = mode }
                }
            }

            VStack(alignment: .leading, spacing: 5) {
                Text("Barra superior")
                    .font(.system(size: 10.5, weight: .medium))
                    .foregroundColor(.secondary)
                MinimalSegment(
                    items: BarMetric.allCases.map { ($0.rawValue, $0.title) },
                    selection: state.barMetric.rawValue
                ) { raw in
                    if let metric = BarMetric(rawValue: raw) { state.barMetric = metric }
                }
            }

            VStack(spacing: 0) {
                MinimalToggleRow(title: "Saldo em conta", isOn: $state.showBankBalance)
                Divider().overlay(Palette.hairline)
                MinimalToggleRow(title: "Falta pagar e Cartões", isOn: $state.showSecondaryCards)
                Divider().overlay(Palette.hairline)
                MinimalToggleRow(title: "Próximos vencimentos", isOn: $state.showUpcomingRows)
                Divider().overlay(Palette.hairline)
                MinimalToggleRow(title: "Filtro de titular", isOn: $state.showOwnerFilter)
                Divider().overlay(Palette.hairline)
                MinimalToggleRow(title: "Assistente rápido", isOn: $state.showQuickAsk)
                Divider().overlay(Palette.hairline)
                MinimalToggleRow(title: "Iniciar com o Mac", isOn: $state.launchAtLogin)
            }
            .padding(.horizontal, 10)
            .background(RoundedRectangle(cornerRadius: 9).fill(Palette.wash))

            VStack(alignment: .leading, spacing: 6) {
                Text("Conexão")
                    .font(.system(size: 10.5, weight: .medium))
                    .foregroundColor(.secondary)

                if state.isPreviewMode {
                    Text(state.baseURL)
                        .font(.system(size: 11))
                        .foregroundColor(.primary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(7)
                        .background(RoundedRectangle(cornerRadius: 7).fill(Palette.wash))
                    Text("••••••••••••••••••••••••")
                        .font(.system(size: 11))
                        .foregroundColor(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(7)
                        .background(RoundedRectangle(cornerRadius: 7).fill(Palette.wash))
                } else {
                    TextField("https://financeiro.palmbook.online", text: $state.baseURL)
                        .textFieldStyle(.plain)
                        .font(.system(size: 11))
                        .padding(7)
                        .background(RoundedRectangle(cornerRadius: 7).fill(Palette.wash))

                    SecureField("Atualizar token (opcional)", text: $state.tokenDraft)
                        .textFieldStyle(.plain)
                        .font(.system(size: 11))
                        .padding(7)
                        .background(RoundedRectangle(cornerRadius: 7).fill(Palette.wash))
                }

                if let error = state.errorMessage {
                    Text(error)
                        .font(.system(size: 10.5))
                        .foregroundColor(Palette.terracotta)
                }

                HStack(spacing: 8) {
                    Button {
                        Task { await state.saveCredentialsAndConnect() }
                    } label: {
                        Text("Salvar")
                            .font(.system(size: 11.5, weight: .semibold))
                            .foregroundColor(Palette.bronzeInkOnFill)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 6)
                            .background(RoundedRectangle(cornerRadius: 7).fill(Palette.bronzeFill))
                    }
                    .buttonStyle(.plain)

                    Button {
                        state.disconnectToken()
                    } label: {
                        Text("Desconectar")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundColor(Palette.terracotta)
                            .padding(.horizontal, 10)
                            .padding(.vertical, 6)
                            .background(RoundedRectangle(cornerRadius: 7).fill(Palette.wash))
                    }
                    .buttonStyle(.plain)
                }
            }

            Divider().overlay(Palette.hairline)

            HStack {
                QuietPillLink(title: "Voltar", hoverID: "settings-back", state: state) { state.showSettings = false }
                Spacer()
                QuietPillLink(title: "Encerrar", hoverID: "settings-quit", state: state) { NSApplication.shared.terminate(nil) }
            }
        }
    }
}

struct MinimalToggleRow: View {
    let title: String
    @Binding var isOn: Bool

    var body: some View {
        Button {
            withAnimation(.easeInOut(duration: 0.14)) { isOn.toggle() }
        } label: {
            HStack {
                Text(title)
                    .font(.system(size: 12))
                    .foregroundColor(.primary)
                Spacer()
                ZStack(alignment: isOn ? .trailing : .leading) {
                    Capsule()
                        .fill(isOn ? Palette.bronzeFill : Palette.track)
                        .frame(width: 28, height: 16)
                    Circle()
                        .fill(Color.white)
                        .shadow(color: .black.opacity(0.18), radius: 1, y: 0.5)
                        .frame(width: 12, height: 12)
                        .padding(2)
                }
            }
            .padding(.vertical, 7.5)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

struct OnboardingView: View {
    @ObservedObject var state: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Conectar ao Lar Finance")
                .font(.system(size: 14.5, weight: .semibold))
                .foregroundColor(.primary)

            Text("Cole seu LAR_FINANCE_API_TOKEN. Ele fica salvo localmente apenas para o seu usuário no Mac.")
                .font(.system(size: 11.5))
                .foregroundColor(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            VStack(spacing: 6) {
                TextField("https://financeiro.palmbook.online", text: $state.baseURL)
                    .textFieldStyle(.plain)
                    .font(.system(size: 11.5))
                    .padding(8)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Palette.wash))

                SecureField("Cole seu LAR_FINANCE_API_TOKEN", text: $state.tokenDraft)
                    .textFieldStyle(.plain)
                    .font(.system(size: 11.5))
                    .padding(8)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Palette.wash))
                    .onSubmit {
                        Task { await state.saveCredentialsAndConnect() }
                    }
            }

            if let error = state.errorMessage {
                Text(error)
                    .font(.system(size: 11))
                    .foregroundColor(Palette.terracotta)
            }

            Button {
                Task { await state.saveCredentialsAndConnect() }
            } label: {
                Text(state.isLoading ? "Conectando…" : "Conectar")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundColor(Palette.bronzeInkOnFill)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 8)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Palette.bronzeFill))
            }
            .buttonStyle(.plain)
            .disabled(state.isLoading)

            Divider().overlay(Palette.hairline)

            HStack {
                QuietPillLink(title: "Abrir portal ↗", hoverID: "onboard-open", state: state) { state.openPortal(subpath: "/plano/") }
                Spacer()
                QuietPillLink(title: "Encerrar", hoverID: "onboard-quit", state: state) { NSApplication.shared.terminate(nil) }
            }
        }
    }
}

// MARK: - Menu Bar Template Icon

func makeMenuBarIcon() -> NSImage {
    let size = NSSize(width: 17, height: 17)
    let img = NSImage(size: size, flipped: true) { _ in
        let s: CGFloat = 17.0 / 32.0
        NSColor.labelColor.setStroke()

        let roof = NSBezierPath()
        roof.move(to: NSPoint(x: 4 * s, y: 14.5 * s))
        roof.line(to: NSPoint(x: 16 * s, y: 5 * s))
        roof.line(to: NSPoint(x: 28 * s, y: 14.5 * s))
        roof.lineWidth = 2.7 * s
        roof.lineCapStyle = .round
        roof.lineJoinStyle = .round
        roof.stroke()

        let lShape = NSBezierPath()
        lShape.move(to: NSPoint(x: 11.2 * s, y: 14.2 * s))
        lShape.line(to: NSPoint(x: 11.2 * s, y: 25.5 * s))
        lShape.line(to: NSPoint(x: 23.2 * s, y: 25.5 * s))
        lShape.lineWidth = 3.1 * s
        lShape.lineCapStyle = .round
        lShape.lineJoinStyle = .round
        lShape.stroke()

        return true
    }
    img.isTemplate = true
    return img
}

// MARK: - AppDelegate & Entry Point

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private var popover: NSPopover!
    private var hostingController: NSHostingController<PopoverRootView>!
    private var state: AppState!
    private var eventMonitor: Any?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        state = AppState()
        state.onStatusBarNeedsUpdate = { [weak self] in
            self?.updateStatusButton()
        }
        state.onAppearanceNeedsUpdate = { [weak self] in
            self?.updateAppearance()
        }
        state.onLayoutNeedsUpdate = { [weak self] in
            guard let self else { return }
            DispatchQueue.main.async {
                guard self.popover.isShown else { return }
                self.popover.contentSize = self.hostingController.sizeThatFits(
                    in: NSSize(width: 308, height: 900)
                )
            }
        }

        popover = NSPopover()
        popover.behavior = .transient
        popover.animates = true
        hostingController = NSHostingController(rootView: PopoverRootView(state: state))
        hostingController.sizingOptions = [.preferredContentSize]
        popover.contentViewController = hostingController
        updateAppearance()

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = statusItem.button {
            btn.image = makeMenuBarIcon()
            btn.imagePosition = .imageLeading
            btn.action = #selector(togglePopover(_:))
            btn.target = self
        }
        updateStatusButton()

        eventMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] _ in
            guard let self, self.popover.isShown else { return }
            self.popover.performClose(nil)
        }

        if state.hasToken {
            Task { await state.refresh() }
        }
    }

    func updateAppearance() {
        popover.appearance = state.appearanceMode.nsAppearance
    }

    func updateStatusButton() {
        guard let btn = statusItem.button else { return }
        let title = state.statusBarTitle
        if title.isEmpty {
            btn.title = ""
            btn.imagePosition = .imageOnly
        } else {
            btn.title = " \(title)"
            btn.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
            btn.imagePosition = .imageLeading
        }
    }

    @objc private func togglePopover(_ sender: Any?) {
        guard let btn = statusItem.button else { return }
        if popover.isShown {
            popover.performClose(sender)
        } else {
            NSApp.activate(ignoringOtherApps: true)
            popover.contentSize = hostingController.sizeThatFits(in: NSSize(width: 308, height: 900))
            popover.show(relativeTo: btn.bounds, of: btn, preferredEdge: .minY)
            Task { await state.refreshIfStale() }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let monitor = eventMonitor {
            NSEvent.removeMonitor(monitor)
        }
    }
}

@MainActor
private func renderPreviewPNG<V: View>(view: V, scheme: ColorScheme, to path: String) -> Bool {
    let framed = view
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .stroke(scheme == .dark ? Color.white.opacity(0.14) : Color.black.opacity(0.10), lineWidth: 1)
        )
        .padding(14)
        .background(scheme == .dark ? Color(red: 0.08, green: 0.085, blue: 0.10) : Color(red: 0.87, green: 0.865, blue: 0.85))
        .environment(\.colorScheme, scheme)

    let renderer = ImageRenderer(content: framed)
    renderer.scale = 2.0
    guard let cgImage = renderer.cgImage else { return false }
    let rep = NSBitmapImageRep(cgImage: cgImage)
    guard let png = rep.representation(using: .png, properties: [:]) else { return false }
    do {
        try png.write(to: URL(fileURLWithPath: path), options: .atomic)
        return true
    } catch {
        return false
    }
}

@main
struct LarFinanceBarMain {
    @MainActor
    static func main() {
        let args = CommandLine.arguments
        let hasRender = args.contains("--render-light") || args.contains("--render-dark") || args.contains("--render-settings")
        if hasRender {
            let previewState = AppState(previewMode: true)
            var ok = true
            if let idx = args.firstIndex(of: "--render-light"), idx + 1 < args.count {
                previewState.showSettings = false
                ok = renderPreviewPNG(view: PopoverRootView(state: previewState, previewScheme: .light), scheme: .light, to: args[idx + 1]) && ok
            }
            if let idx = args.firstIndex(of: "--render-dark"), idx + 1 < args.count {
                previewState.showSettings = false
                ok = renderPreviewPNG(view: PopoverRootView(state: previewState, previewScheme: .dark), scheme: .dark, to: args[idx + 1]) && ok
            }
            if let idx = args.firstIndex(of: "--render-settings"), idx + 1 < args.count {
                previewState.showSettings = true
                ok = renderPreviewPNG(view: PopoverRootView(state: previewState, previewScheme: .light), scheme: .light, to: args[idx + 1]) && ok
            }
            exit(ok ? 0 : 1)
        }

        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.run()
    }
}
