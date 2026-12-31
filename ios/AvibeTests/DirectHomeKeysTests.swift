import Security
import XCTest
@testable import Avibe

/// The App's kept transport keys (`DirectHomeKeys`): made once for an account
/// and instance, and ended with the sign-in, the account's list, and the App.
@MainActor
final class DirectHomeKeysTests: XCTestCase {
    private var keychain: DirectHomeMemoryKeychain!
    private var defaults: UserDefaults!
    private var suite: String!
    private var made = 0

    override func setUp() async throws {
        keychain = DirectHomeMemoryKeychain()
        suite = "DirectHomeKeysTests." + UUID().uuidString
        defaults = UserDefaults(suiteName: suite)
        made = 0
    }

    override func tearDown() async throws {
        defaults.removePersistentDomain(forName: suite)
    }

    /// The App as it is after a launch: its own objects, the same Keychain
    /// and preferences.
    private func launch() -> DirectHomeKeys {
        DirectHomeKeys(
            store: DirectHomeKeychainStore(itemAccess: keychain),
            defaults: defaults,
            makeKey: { [unowned self] in
                self.made += 1
                return DirectIrohLaunchKey(
                    secret: Data(repeating: UInt8(self.made), count: 32),
                    endpointID: DirectEndpointID(bytes: Data(repeating: UInt8(0x80 + self.made), count: 32))!
                )
            }
        )
    }

    private let home = DirectHomeBinding(accountID: "acct_1", instanceID: "inst_1")
    private let other = DirectHomeBinding(accountID: "acct_1", instanceID: "inst_2")

    func testAKeyIsMadeOnceForAnAccountAndInstanceAndIsTheSameAfterARelaunch() throws {
        let first = try XCTUnwrap(launch().key(for: home))
        XCTAssertEqual(launch().key(for: home)?.endpointID, first.endpointID)
        XCTAssertEqual(launch().key(for: home)?.secret, first.secret)
        XCTAssertEqual(made, 1)
        // Another instance, and the same instance under another account, have their own.
        let second = try XCTUnwrap(launch().key(for: other))
        let third = try XCTUnwrap(launch().key(for: DirectHomeBinding(accountID: "acct_2", instanceID: "inst_1")))
        XCTAssertEqual(Set([first.endpointID, second.endpointID, third.endpointID]).count, 3)
        // Without an account or an instance there is nothing to keep a key for.
        XCTAssertNil(launch().key(for: DirectHomeBinding(accountID: "", instanceID: "inst_1")))
        XCTAssertEqual(made, 3)
    }

    func testTheItemIsReadableOnlyWhileUnlockedOnThisDeviceAndNeverSynchronized() throws {
        _ = try XCTUnwrap(launch().key(for: home))
        let item = try XCTUnwrap(keychain.items.values.first)
        XCTAssertEqual(keychain.items.count, 1)
        XCTAssertEqual(
            item[kSecAttrAccessible as String] as? String,
            kSecAttrAccessibleWhenUnlockedThisDeviceOnly as String
        )
        XCTAssertEqual(item[kSecAttrSynchronizable as String] as? Bool, false)
    }

    func testSigningOutEndsEveryKeyAndALapsedSessionEndsNone() throws {
        let keys = launch()
        let first = try XCTUnwrap(keys.key(for: home))
        // avibe.bot does not answer, or the account session lapsed: the
        // instance is still the person's own.
        keys.accountEvent(.authorizationUnavailable)
        keys.accountEvent(.signedOut(explicit: false))
        XCTAssertEqual(launch().key(for: home)?.endpointID, first.endpointID)
        keys.accountEvent(.signedOut(explicit: true))
        XCTAssertTrue(keychain.items.isEmpty)
        XCTAssertNotEqual(try XCTUnwrap(launch().key(for: home)).endpointID, first.endpointID)
    }

    func testTheAccountsConfirmedListEndsOtherAccountsAndUnlistedInstances() throws {
        let keys = launch()
        let kept = try XCTUnwrap(keys.key(for: home))
        let unlisted = try XCTUnwrap(keys.key(for: other))
        let stranger = DirectHomeBinding(accountID: "acct_2", instanceID: "inst_1")
        let strangers = try XCTUnwrap(keys.key(for: stranger))
        keys.accountEvent(.authenticated(accountID: "acct_1", instanceIDs: ["inst_1", "inst_9"]))
        XCTAssertEqual(launch().key(for: home)?.endpointID, kept.endpointID)
        XCTAssertNotEqual(try XCTUnwrap(launch().key(for: other)).endpointID, unlisted.endpointID)
        XCTAssertNotEqual(try XCTUnwrap(launch().key(for: stranger)).endpointID, strangers.endpointID)
    }

    func testAnErasureTheLockedKeychainRefusesIsDoneBeforeAnythingIsReadAgain() throws {
        let keys = launch()
        let first = try XCTUnwrap(keys.key(for: home))
        _ = try XCTUnwrap(keys.key(for: other))
        keychain.status = errSecInteractionNotAllowed
        keys.accountEvent(.signedOut(explicit: true))
        // Locked: no key is given, and none is made for this binding.
        XCTAssertNil(keys.key(for: home))
        XCTAssertEqual(made, 2)
        keychain.status = nil
        // Unlocked, and after a relaunch too: the old key is gone first.
        XCTAssertNotEqual(try XCTUnwrap(launch().key(for: home)).endpointID, first.endpointID)

        // The same for a confirmed list, and a later list does not bring back what an earlier one ended.
        let again = launch()
        let unlisted = try XCTUnwrap(again.key(for: other))
        keychain.status = errSecInteractionNotAllowed
        again.accountEvent(.authenticated(accountID: "acct_1", instanceIDs: ["inst_1"]))
        again.accountEvent(.authenticated(accountID: "acct_1", instanceIDs: ["inst_1", "inst_2"]))
        // What is owed stays one list, however often avibe.bot answers while the iPhone is locked.
        XCTAssertEqual(defaults.array(forKey: "bot.avibe.direct.home.owedLists")?.count, 1)
        XCTAssertNil(again.key(for: other))
        keychain.status = nil
        XCTAssertNotEqual(try XCTUnwrap(launch().key(for: other)).endpointID, unlisted.endpointID)

        // Another account's list while one is still owed leaves nothing of either account.
        let last = launch()
        let mine = try XCTUnwrap(last.key(for: home))
        keychain.status = errSecInteractionNotAllowed
        last.accountEvent(.authenticated(accountID: "acct_1", instanceIDs: ["inst_1"]))
        last.accountEvent(.authenticated(accountID: "acct_2", instanceIDs: ["inst_1"]))
        XCTAssertEqual(defaults.array(forKey: "bot.avibe.direct.home.owedLists")?.count, 1)
        keychain.status = nil
        XCTAssertNotEqual(try XCTUnwrap(launch().key(for: home)).endpointID, mine.endpointID)
    }

    func testAKeyThatOutlivedTheAppsDeletionIsErasedUnread() throws {
        let first = try XCTUnwrap(launch().key(for: home))
        // The App is deleted and installed again: its preferences are gone,
        // the Keychain item is not.
        defaults.removePersistentDomain(forName: suite)
        XCTAssertEqual(keychain.items.count, 1)
        let reads = keychain.reads
        let fresh = launch()
        let second = try XCTUnwrap(fresh.key(for: home))
        XCTAssertNotEqual(second.endpointID, first.endpointID)
        XCTAssertNotEqual(second.secret, first.secret)
        // Erased before the first read, not read and then dropped.
        XCTAssertEqual(keychain.firstOperationSince(reads), "delete")
    }

    func testAnUnreadableItemOrOneThatIsNoKeyIsDroppedAndAnotherIsMade() throws {
        let keys = launch()
        let first = try XCTUnwrap(keys.key(for: home))
        let name = try XCTUnwrap(keychain.items.keys.first)
        keychain.items[name]?[kSecValueData as String] = Data("not json".utf8)
        XCTAssertNotEqual(try XCTUnwrap(launch().key(for: home)).endpointID, first.endpointID)
        // A stored entry of the wrong size.
        keychain.items[name]?[kSecValueData as String] = Data(
            #"{"version":1,"state":{"keys":{"acct_1\u0000inst_1":{"secret":"AAEC","endpointID":"zz"}}}}"#.utf8
        )
        XCTAssertNotNil(launch().key(for: home))
        // A Keychain that cannot keep the new key gives none: it would be another at the next launch.
        keychain.items.removeAll()
        keychain.failsWrites = true
        XCTAssertNil(launch().key(for: home))
    }
}

/// The Keychain as a dictionary, with the order of what was asked of it.
final class DirectHomeMemoryKeychain: PushKeychainItemAccessing {
    var items: [String: [String: Any]] = [:]
    /// Answers everything with this status: the iPhone is locked.
    var status: OSStatus?
    var failsWrites = false
    private(set) var operations: [String] = []

    var reads: Int {
        operations.count
    }

    func firstOperationSince(_ count: Int) -> String? {
        operations.dropFirst(count).first
    }

    private func key(_ query: [String: Any]) -> String {
        (query[kSecAttrService as String] as? String ?? "") + "/" + (query[kSecAttrAccount as String] as? String ?? "")
    }

    func copyMatching(_ query: [String: Any]) -> (OSStatus, Any?) {
        operations.append("read")
        if let status { return (status, nil) }
        guard let item = items[key(query)] else { return (errSecItemNotFound, nil) }
        return (errSecSuccess, item[kSecValueData as String])
    }

    func update(_ query: [String: Any], attributes: [String: Any]) -> OSStatus {
        operations.append("update")
        if let status { return status }
        guard items[key(query)] != nil else { return errSecItemNotFound }
        if failsWrites { return errSecNotAvailable }
        items[key(query)]?.merge(attributes) { _, new in new }
        return errSecSuccess
    }

    func add(_ attributes: [String: Any]) -> OSStatus {
        operations.append("add")
        if let status { return status }
        if failsWrites { return errSecNotAvailable }
        guard items[key(attributes)] == nil else { return errSecDuplicateItem }
        items[key(attributes)] = attributes
        return errSecSuccess
    }

    func delete(_ query: [String: Any]) -> OSStatus {
        operations.append("delete")
        if let status { return status }
        return items.removeValue(forKey: key(query)) == nil ? errSecItemNotFound : errSecSuccess
    }
}
