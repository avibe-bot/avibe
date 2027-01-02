import Foundation

struct HealthConnectionTarget: Equatable, Sendable {
    let accountID: String
    let instanceID: String
    let name: String
    let origin: String
}

/// Read-only snapshot of Apple Health status for the bundled Account screen (`health.status`).
struct HealthAccountStatus: Equatable, Sendable {
    /// Whether Apple Health is available on this device and this account has an Avibe to show.
    let available: Bool
    /// Whether this phone is currently synced to an Avibe under the current account.
    let connected: Bool
    /// The Avibe this phone is synced to, when `connected` is true.
    let syncedInstanceID: String?
    let syncedInstanceName: String?
    /// Whether the signed-in account owns the target Avibe (only the owner can connect).
    let canConnect: Bool

    var jsonObject: [String: Any] {
        [
            "available": available,
            "connected": connected,
            "synced_instance_id": syncedInstanceID ?? NSNull(),
            "synced_instance_name": syncedInstanceName ?? NSNull(),
            "can_connect": canConnect,
        ]
    }
}

/// Which of the three Apple Health sheet forms opens from the Account page's Apple Health row.
///
/// Forms (Product + iOS lead, 2027-01-02):
/// 1. `ownerNotConnected`: owner of the target Avibe, not synced yet — shows the existing connect sheet.
/// 2. `ownerConnected`: already synced to this phone's paired Avibe — shows the synced state sentence
///    in place of the connect button.
/// 3. `member`: signed-in account is a member of the target Avibe — shows member-accurate copy,
///    no connect button (replaced with "Only the owner of this Avibe can connect."), and no (i) button.
enum HealthAccountSheetForm: Equatable, Identifiable {
    case ownerNotConnected(target: HealthConnectionTarget, metrics: [String])
    case ownerConnected(target: HealthConnectionTarget, metrics: [String])
    case member(target: HealthConnectionTarget, metrics: [String])

    var id: String {
        switch self {
        case .ownerNotConnected(let target, _): return "owner-off:\(target.instanceID)"
        case .ownerConnected(let target, _): return "owner-on:\(target.instanceID)"
        case .member(let target, _): return "member:\(target.instanceID)"
        }
    }

    var target: HealthConnectionTarget {
        switch self {
        case .ownerNotConnected(let target, _),
             .ownerConnected(let target, _),
             .member(let target, _):
            return target
        }
    }

    var metrics: [String] {
        switch self {
        case .ownerNotConnected(_, let metrics),
             .ownerConnected(_, let metrics),
             .member(_, let metrics):
            return metrics
        }
    }
}

/// Inputs to `HealthAccountResolver`, decoupled from UIKit/HealthKit/Keychain for unit testing.
struct HealthAccountSnapshot: Equatable {
    struct ConnectedPairing: Equatable {
        let accountID: String
        let instanceID: String
        let origin: String
        let confirmedMetrics: [String]
    }

    let healthDataAvailable: Bool
    let accountID: String?
    let instances: [MobileInstance]
    let selectedInstanceID: String?
    let connectedPairing: ConnectedPairing?
    /// Supported Health metrics shown when not yet connected.
    let supportedMetrics: [String]
}

/// Pure resolver for the Account page's Apple Health row status and sheet form.
enum HealthAccountResolver {
    static func resolve(
        _ snapshot: HealthAccountSnapshot
    ) -> (status: HealthAccountStatus, form: HealthAccountSheetForm?) {
        guard snapshot.healthDataAvailable,
              let accountID = snapshot.accountID,
              !accountID.isEmpty
        else {
            return (
                HealthAccountStatus(
                    available: false,
                    connected: false,
                    syncedInstanceID: nil,
                    syncedInstanceName: nil,
                    canConnect: false
                ),
                nil
            )
        }

        // 1. Already connected on this phone under the current account.
        if let pairing = snapshot.connectedPairing, pairing.accountID == accountID {
            let matchedInstance = snapshot.instances.first { $0.id == pairing.instanceID }
            let instanceName = matchedInstance?.name ?? fallbackHostName(from: pairing.origin)
            let origin = matchedInstance.flatMap { WebOrigin(url: $0.url)?.serialized } ?? pairing.origin
            let target = HealthConnectionTarget(
                accountID: accountID,
                instanceID: pairing.instanceID,
                name: instanceName,
                origin: origin
            )
            let metrics = pairing.confirmedMetrics.isEmpty ? snapshot.supportedMetrics : pairing.confirmedMetrics
            let status = HealthAccountStatus(
                available: true,
                connected: true,
                syncedInstanceID: pairing.instanceID,
                syncedInstanceName: instanceName,
                canConnect: matchedInstance?.relationship == "owner" || matchedInstance == nil
            )
            return (status, .ownerConnected(target: target, metrics: metrics))
        }

        // 2. Not connected: prefer an ONLINE Avibe the signed-in account owns (selected if owned
        //    and online, else first owned and online); if all owned Avibes are offline, fall back
        //    to an owned one only as unavailable for connect (canConnect: false) or member sheet.
        let selected = snapshot.selectedInstanceID.flatMap { id in
            snapshot.instances.first { $0.id == id }
        }
        let onlineOwned = (selected?.relationship == "owner" && selected?.available == true ? selected : nil)
            ?? snapshot.instances.first { $0.relationship == "owner" && $0.available }
        let anyOwned = (selected?.relationship == "owner" ? selected : nil)
            ?? snapshot.instances.first { $0.relationship == "owner" }
        let targetInstance: MobileInstance? =
            onlineOwned
            ?? (anyOwned == nil ? (selected ?? snapshot.instances.first) : nil)

        guard let instance = targetInstance,
              let origin = WebOrigin(url: instance.url)?.serialized
        else {
            // Signed in with no connectable Avibe yet (no instances, or every owned Avibe is offline).
            return (
                HealthAccountStatus(
                    available: false,
                    connected: false,
                    syncedInstanceID: nil,
                    syncedInstanceName: nil,
                    canConnect: false
                ),
                nil
            )
        }

        let target = HealthConnectionTarget(
            accountID: accountID,
            instanceID: instance.id,
            name: instance.name,
            origin: origin
        )
        let isOwner = instance.relationship == "owner"
        let status = HealthAccountStatus(
            available: true,
            connected: false,
            syncedInstanceID: nil,
            syncedInstanceName: nil,
            canConnect: isOwner
        )
        let form: HealthAccountSheetForm = isOwner
            ? .ownerNotConnected(target: target, metrics: snapshot.supportedMetrics)
            : .member(target: target, metrics: snapshot.supportedMetrics)
        return (status, form)
    }

    private static func fallbackHostName(from origin: String) -> String {
        URL(string: origin)?.host ?? origin
    }
}
