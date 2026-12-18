import EventKit
import Foundation
import SwiftUI
import UIKit
import UserNotifications
import XCTest
@testable import Avibe

final class SystemScheduleTests: XCTestCase {
    private let now = Date(timeIntervalSince1970: 1_800_000_000)

    // MARK: Claimed removals and their deadline (#4510)

    private func claimedContext(owner: SystemScheduleManagementOwner) -> SystemScheduleContext {
        SystemScheduleContext(owner: owner, link: DeviceLinkUse(
            accountID: "account-1", instanceID: "instance-1", origin: "https://instance-one.example",
            bearer: "bearer", deviceID: "dev_1", linkEpoch: testEpoch(3), generation: 0
        ))
    }

    /// A set alarm, through the given coordinator.
    @MainActor
    private func scheduled(_ coordinator: SystemScheduleCoordinator, context: SystemScheduleContext) async {
        let receipt = await coordinator.schedule(makeRequest(requestID: "create"), context: context,
            creationFence: { nil }, postWriteFence: { nil })
        XCTAssertEqual(receipt.state, .scheduled)
    }

    /// A late claimed cancel starts nothing: a reservation still being
    /// confirmed and a set item stay as they are.
    @MainActor
    func testALateClaimedCancelStartsNothing() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { self.now })
        let context = claimedContext(owner: owner)
        func lifecycle() -> StoredSystemSchedule.Lifecycle? {
            store.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle
        }
        var admitted = 0
        XCTAssertNil(coordinator.prepare(makeRequest(requestID: "create"), context: context))
        let early = await coordinator.cancel(makeCancelRequest(requestID: "cancel-0"), context: context,
            deadline: now, onAdmitted: { admitted += 1 }, stillCurrent: { true })
        XCTAssertEqual(early.state, .expired)
        XCTAssertEqual(early.error?.code, "expired")
        XCTAssertEqual(lifecycle(), .reserved)

        await scheduled(coordinator, context: context)
        let late = await coordinator.cancel(makeCancelRequest(), context: context, deadline: now,
            onAdmitted: { admitted += 1 }, stillCurrent: { true })
        XCTAssertEqual(late.state, .expired)
        XCTAssertEqual(lifecycle(), .managedScheduled)
        XCTAssertEqual(platform.cancelCalls, 0)
        XCTAssertEqual(admitted, 0, "nothing admitted")
    }

    /// In time, the decision is the durable write: the caller hears it was
    /// admitted once that write is made.
    @MainActor
    func testAClaimedCancelInTimeIsAdmittedAtItsLedgerWrite() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { self.now })
        let context = claimedContext(owner: owner)
        XCTAssertNil(coordinator.prepare(makeRequest(requestID: "create"), context: context))
        var lifecycleWhenAdmitted: StoredSystemSchedule.Lifecycle?
        let cancel = await coordinator.cancel(makeCancelRequest(), context: context, deadline: now.addingTimeInterval(1),
            onAdmitted: {
                lifecycleWhenAdmitted = store.record(operationID: "operation-1", instanceID: "instance-1",
                                                     owner: owner)?.lifecycle
            }, stillCurrent: { true })
        XCTAssertEqual(cancel.state, .cancelled)
        XCTAssertEqual(lifecycleWhenAdmitted, .closedNoItem)
    }

    /// A removal admitted in time is the device's to finish: stopped before
    /// the OS, recovery after a restart completes it, and so does a late
    /// claim for it.
    @MainActor
    func testAnAdmittedClaimedRemovalIsCompletedAfterItsDeadline() async throws {
        for byRecovery in [true, false] {
            let (directory, store) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
            let platform = SystemSchedulePlatformSpy()
            let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { self.now })
            let context = claimedContext(owner: owner)
            await scheduled(coordinator, context: context)
            var current = true
            platform.onBeforeCancelWrite = { current = false }
            let stopped = await coordinator.cancel(makeCancelRequest(), context: context, stillCurrent: { current })
            XCTAssertEqual(stopped.state, .staleContext)
            XCTAssertEqual(platform.cancelWriteCalls, 0)
            platform.onBeforeCancelWrite = nil
            let restartedStore = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
            let restarted = SystemScheduleCoordinator(platform: platform, store: restartedStore, now: { self.now })
            if byRecovery {
                await restarted.retryPendingCleanup()
            } else {
                let late = await restarted.cancel(makeCancelRequest(requestID: "cancel-2"), context: context,
                    deadline: now, stillCurrent: { true })
                XCTAssertEqual(late.state, .cancelled)
            }
            XCTAssertEqual(platform.cancelWriteCalls, 1, "byRecovery: \(byRecovery)")
            XCTAssertEqual(restartedStore.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle,
                           .closedRemoved, "byRecovery: \(byRecovery)")
        }
    }

    /// A claimed cancel's first decision whose write fails is not admitted:
    /// no later retry of the ledger makes it, so recovery past the deadline
    /// removes nothing and a reservation stays one.
    @MainActor
    func testAFailedAdmissionWriteIsNeverPromotedLater() async throws {
        for reservation in [false, true] {
            let (directory, initial) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let owner = try XCTUnwrap(initial.managementOwner(accountID: "account-1"))
            var failCommits = false
            let store = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"),
                fileIO: FaultingSystemScheduleFileIO(beforeRename: { if failCommits { throw CocoaError(.fileWriteUnknown) } }))
            var clock = now
            let platform = SystemSchedulePlatformSpy()
            let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { clock })
            let context = claimedContext(owner: owner)
            if reservation {
                XCTAssertNil(coordinator.prepare(makeRequest(requestID: "create"), context: context))
            } else {
                await scheduled(coordinator, context: context)
            }
            let before = store.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle
            failCommits = true
            var admitted = 0
            let failed = await coordinator.cancel(makeCancelRequest(), context: context,
                deadline: now.addingTimeInterval(10), onAdmitted: { admitted += 1 }, stillCurrent: { true })
            XCTAssertEqual(failed.error?.code, "local_state_write_failed", "reservation: \(reservation)")
            XCTAssertEqual(admitted, 0)
            failCommits = false
            clock = now.addingTimeInterval(20)
            await coordinator.retryPendingCleanup()
            XCTAssertTrue(store.retryCommit())
            XCTAssertEqual(platform.cancelWriteCalls, 0, "reservation: \(reservation)")
            let reread = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
            XCTAssertEqual(reread.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle,
                           before, "reservation: \(reservation)")
        }
    }

    /// A late claimed cancel that finds a create still being confirmed
    /// leaves nothing a confirmed create could join: the create goes on.
    @MainActor
    @available(iOS 26.0, *)
    func testALateClaimedCancelLeavesNoSlotForAConfirmedCreateToJoin() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { self.now })
        let context = claimedContext(owner: owner)
        XCTAssertNil(coordinator.prepare(makeRequest(requestID: "create"), context: context))
        // Starts on this turn and runs to its first suspension before the next
        // line: the cancel has been decided, whatever the scheduler does next.
        let cancel = Task.immediate { @MainActor in
            await coordinator.cancel(self.makeCancelRequest(), context: context, deadline: self.now,
                stillCurrent: { true })
        }
        // The person confirms now.
        let created = await coordinator.schedule(makeRequest(requestID: "create"), context: context,
            creationFence: { nil }, postWriteFence: { nil })
        let cancelled = await cancel.value
        XCTAssertEqual(cancelled.state, .expired)
        XCTAssertEqual(created.state, .scheduled)
        XCTAssertEqual(platform.scheduleCalls, 1)
    }

    /// A claimed cancel decided in time is not undone by the clock passing
    /// before its driver runs: a create confirmed meanwhile joins a cancel
    /// that was admitted, and both answer `cancelled`.
    @MainActor
    @available(iOS 26.0, *)
    func testAClaimedCancelIsDecidedWhenItsSlotIsInstalled() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        var clock = now
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { clock })
        let context = claimedContext(owner: owner)
        XCTAssertNil(coordinator.prepare(makeRequest(requestID: "create"), context: context))
        // Starts on this turn and runs to its first suspension before the next
        // line: its slot is installed before the clock moves.
        let cancel = Task.immediate { @MainActor in
            await coordinator.cancel(self.makeCancelRequest(), context: context,
                deadline: self.now.addingTimeInterval(1), stillCurrent: { true })
        }
        clock = now.addingTimeInterval(2)
        let created = await coordinator.schedule(makeRequest(requestID: "create"), context: context,
            creationFence: { nil }, postWriteFence: { nil })
        let cancelled = await cancel.value
        XCTAssertEqual(cancelled.state, .cancelled)
        XCTAssertEqual(created.state, .cancelled)
        XCTAssertEqual(platform.scheduleCalls, 0)
    }

    /// A claimed cancel's decision and its first ledger write are one step:
    /// the obligation is durable before anything is queued.
    @MainActor
    func testAClaimedRemovalIsDurableInTheTurnItIsDecided() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let ledgerURL = directory.appendingPathComponent("ledger.json")
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        var clock = now
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { clock })
        let context = claimedContext(owner: owner)
        await scheduled(coordinator, context: context)
        let cleanupSuspended = expectation(description: "platform cleanup suspended before ledger close")
        platform.suspendCancelAfterWrite = true
        platform.onCancelSuspended = { cleanupSuspended.fulfill() }
        var admitted = 0
        var lifecycleAtAdmission: StoredSystemSchedule.Lifecycle?
        var cancelCallsAtAdmission: Int?
        var cancelWriteCallsAtAdmission: Int?
        let cancel = Task { @MainActor in
            await coordinator.cancel(
                self.makeCancelRequest(),
                context: context,
                deadline: self.now.addingTimeInterval(1),
                onAdmitted: {
                    admitted += 1
                    cancelCallsAtAdmission = platform.cancelCalls
                    cancelWriteCallsAtAdmission = platform.cancelWriteCalls
                    let reader = FileSystemSystemScheduleStore(fileURL: ledgerURL)
                    lifecycleAtAdmission = reader.record(
                        operationID: "operation-1",
                        instanceID: "instance-1",
                        owner: owner
                    )?.lifecycle
                    clock = self.now.addingTimeInterval(2)
                },
                stillCurrent: { true }
            )
        }
        await fulfillment(of: [cleanupSuspended], timeout: 3)
        XCTAssertEqual(admitted, 1)
        XCTAssertEqual(cancelCallsAtAdmission, 0, "no OS removal is started before admission is durable")
        XCTAssertEqual(cancelWriteCallsAtAdmission, 0, "no OS removal write precedes durable admission")
        XCTAssertEqual(
            lifecycleAtAdmission,
            .managedCleanupPending,
            "durable before its cleanup is queued"
        )
        let readerWhileSuspended = FileSystemSystemScheduleStore(fileURL: ledgerURL)
        XCTAssertEqual(
            readerWhileSuspended.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle,
            .managedCleanupPending,
            "still pending on disk until platform cleanup completes"
        )
        platform.resumeCancel()
        let receipt = await cancel.value
        XCTAssertEqual(receipt.state, .cancelled)
        XCTAssertEqual(platform.cancelWriteCalls, 1)
        let readerAfterCleanup = FileSystemSystemScheduleStore(fileURL: ledgerURL)
        XCTAssertEqual(
            readerAfterCleanup.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle,
            .closedRemoved,
            "closed on disk once platform cleanup completes"
        )
    }

    /// The deadline is read after the cancel's checks and ledger read: a
    /// cutoff passing during them leaves nothing admitted.
    @MainActor
    func testAClaimedCancelReadsTheClockAfterItsChecks() async throws {
        let (directory, initial) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(initial.managementOwner(accountID: "account-1"))
        let io = FaultingSystemScheduleFileIO()
        let store = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"), fileIO: io)
        var clock = now
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { clock })
        let context = claimedContext(owner: owner)
        await scheduled(coordinator, context: context)
        // The cancel's own commit barrier reads first; the cutoff passes
        // during admission's re-read, inside its checks.
        var reads = 0
        io.onRead = {
            reads += 1
            if reads == 2 { clock = self.now.addingTimeInterval(2) }
        }
        var admitted = 0
        let receipt = await coordinator.cancel(makeCancelRequest(), context: context,
            deadline: now.addingTimeInterval(1), onAdmitted: { admitted += 1 }, stillCurrent: { true })
        XCTAssertEqual(receipt.state, .expired)
        XCTAssertEqual(admitted, 0)
        XCTAssertEqual(platform.cancelWriteCalls, 0)
        XCTAssertEqual(store.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle,
                       .managedScheduled)
        XCTAssertGreaterThanOrEqual(reads, 2, "the admission re-read the ledger")
    }

    /// An admission write that failed after its rename is written back at
    /// once: a reopened ledger holds the record as it was, so recovery
    /// removes nothing.
    @MainActor
    func testAnAdmissionThatFailedAfterItsRenameIsWrittenBack() async throws {
        let (directory, initial) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(initial.managementOwner(accountID: "account-1"))
        var failNextDirectorySync = false
        let store = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"),
            fileIO: FaultingSystemScheduleFileIO(checkpoint: { point in
                if point == .beforeDirectorySync, failNextDirectorySync {
                    failNextDirectorySync = false
                    throw CocoaError(.fileWriteUnknown)
                }
            }))
        var clock = now
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { clock })
        let context = claimedContext(owner: owner)
        await scheduled(coordinator, context: context)
        failNextDirectorySync = true
        let failed = await coordinator.cancel(makeCancelRequest(), context: context,
            deadline: now.addingTimeInterval(10), stillCurrent: { true })
        XCTAssertEqual(failed.error?.code, "local_state_write_failed")
        // The process ends here; a new one reads the file.
        clock = now.addingTimeInterval(20)
        let reopened = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
        XCTAssertEqual(reopened.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle,
                       .managedScheduled)
        await SystemScheduleCoordinator(platform: platform, store: reopened, now: { clock }).retryPendingCleanup()
        XCTAssertEqual(platform.cancelWriteCalls, 0)
    }

    /// A claimed cancel that finds a create whose driver has not run yet
    /// makes its decision durable at once, in time: the create then starts
    /// nothing.
    @MainActor
    @available(iOS 26.0, *)
    func testAClaimedCancelFencesAQueuedCreateDurablyAtOnce() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { self.now })
        let context = claimedContext(owner: owner)
        // The create starts on this turn and runs to its first suspension: its
        // slot is installed and its driver is queued, and nothing else on the
        // main actor runs before the lines below reach their own suspension
        // (the cancel's `await`). The driver therefore cannot have run, and
        // cannot run before `onAdmitted`, whatever the scheduler does.
        let create = Task.immediate { @MainActor in
            await coordinator.schedule(self.makeRequest(requestID: "create"), context: context,
                creationFence: { nil }, postWriteFence: { nil })
        }
        XCTAssertEqual(store.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle,
                       .reserved, "the driver has not run")
        var fenced: StoredSystemSchedule.Lifecycle?
        // Decided and admitted in this same turn: its first suspension is
        // after `onAdmitted`.
        let cancelled = await coordinator.cancel(makeCancelRequest(), context: context,
            deadline: now.addingTimeInterval(10),
            onAdmitted: {
                fenced = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
                    .record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle
            }, stillCurrent: { true })
        let created = await create.value
        XCTAssertEqual(fenced, .closedNoItem, "durable before it counted as admitted")
        XCTAssertEqual(created.state, .cancelled)
        XCTAssertEqual(cancelled.state, .cancelled)
        XCTAssertEqual(platform.scheduleCalls, 0)
        XCTAssertEqual(platform.cancelCalls, 0, "nothing was created, so nothing is removed")
        XCTAssertEqual(FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
            .record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle, .closedNoItem)
    }

    /// A late claimed cancel while a create is with the OS revokes nothing:
    /// the create finishes as set and nothing is removed.
    @MainActor
    func testALateClaimedCancelLeavesAnOutstandingCreateAlone() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let platform = SystemSchedulePlatformSpy()
        platform.suspendScheduleAfterWrite = true
        let created = expectation(description: "create issued")
        platform.onScheduleSuspended = { created.fulfill() }
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { self.now })
        let context = claimedContext(owner: owner)
        let create = Task { @MainActor in
            await coordinator.schedule(self.makeRequest(requestID: "create"), context: context,
                creationFence: { nil }, postWriteFence: { nil })
        }
        await fulfillment(of: [created], timeout: 3)
        let cancel = await coordinator.cancel(makeCancelRequest(), context: context, deadline: now, stillCurrent: { true })
        XCTAssertEqual(cancel.state, .expired)
        platform.resumeSchedule()
        let receipt = await create.value
        XCTAssertEqual(receipt.state, .scheduled)
        XCTAssertEqual(platform.cancelCalls, 0)
        XCTAssertEqual(store.record(operationID: "operation-1", instanceID: "instance-1", owner: owner)?.lifecycle,
                       .managedScheduled)
    }

    /// A create stopped by a lapse before any effect may be asked again,
    /// unless a cancel answered meanwhile in time: that fence holds across a
    /// restart. A late cancel fences nothing.
    @MainActor
    func testACancelAfterALapseFencesTheCreateAcrossARestart() async throws {
        for (cancelled, lateCancel) in [(false, false), (true, false), (false, true)] {
            let (directory, store) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
            let platform = SystemSchedulePlatformSpy()
            let coordinator = SystemScheduleCoordinator(platform: platform, store: store, now: { self.now })
            let context = claimedContext(owner: owner)
            let request = makeRequest(requestID: "create")
            XCTAssertNil(coordinator.prepare(request, context: context))
            let lapsed = coordinator.finishWithoutEffect(request, context: context, state: .staleContext,
                                                         code: "stale_context", message: nil)
            XCTAssertEqual(lapsed.state, .staleContext)
            if cancelled {
                let cancel = await coordinator.cancel(makeCancelRequest(), context: context, stillCurrent: { true })
                XCTAssertEqual(cancel.state, .cancelled)
            }
            if lateCancel {
                let cancel = await coordinator.cancel(makeCancelRequest(), context: context, deadline: now, stillCurrent: { true })
                XCTAssertEqual(cancel.state, .expired)
            }
            let restartedStore = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
            let restarted = SystemScheduleCoordinator(platform: platform, store: restartedStore, now: { self.now })
            let again = restarted.prepare(request, context: context)
            if cancelled {
                XCTAssertEqual(again?.state, .cancelled, "fenced")
            } else {
                XCTAssertNil(again, "asked again")
            }
            XCTAssertEqual(platform.scheduleCalls, 0)
        }
    }

    func testRequestParserRequiresTheClosedVersionOneShape() throws {
        let request = try XCTUnwrap(SystemScheduleRequest.parse(validParams()))
        XCTAssertEqual(request.requestID, "request-1")
        XCTAssertEqual(request.operationID, "operation-1")
        XCTAssertEqual(request.kind, .alarm)
        XCTAssertEqual(request.title, "Take medicine")
        XCTAssertEqual(request.timeZoneIdentifier, "Asia/Shanghai")
        XCTAssertEqual(request.instanceID, "instance-1")
        XCTAssertEqual(request.sessionID, "session-1")

        var missingRecurrence = validParams()
        missingRecurrence.removeValue(forKey: "recurrence")
        XCTAssertNil(SystemScheduleRequest.parse(missingRecurrence))

        var recurring = validParams()
        recurring["recurrence"] = ["frequency": "daily"]
        XCTAssertNil(SystemScheduleRequest.parse(recurring))

        var extra = validParams()
        extra["platform"] = "AlarmKit"
        XCTAssertNil(SystemScheduleRequest.parse(extra))

        var invalidZone = validParams()
        invalidZone["timeZone"] = "Not/AZone"
        XCTAssertNil(SystemScheduleRequest.parse(invalidZone))

        for invalidIdentifier in ["hidden\u{7f}control", "hidden\u{200e}format"] {
            var invalidOperation = validParams()
            invalidOperation["operationId"] = invalidIdentifier
            XCTAssertNil(SystemScheduleRequest.parse(invalidOperation))
        }
    }

    func testCancelParserRequiresPurposeAndKeepsTheProductSurfaceClosed() throws {
        let params: [String: Any] = [
            "requestId": "cancel-1",
            "operationId": "operation-1",
            "kind": "reminder",
            "purpose": "user",
        ]
        XCTAssertEqual(
            SystemScheduleCancelRequest.parse(params),
            SystemScheduleCancelRequest(
                requestID: "cancel-1",
                operationID: "operation-1",
                kind: .reminder,
                purpose: .user
            )
        )

        var compensation = params
        compensation["purpose"] = "compensation"
        XCTAssertNil(SystemScheduleCancelRequest.parse(compensation))

        var missingPurpose = params
        missingPurpose.removeValue(forKey: "purpose")
        XCTAssertNil(SystemScheduleCancelRequest.parse(missingPurpose))

        var extra = params
        extra["systemIdentifier"] = "raw-platform-id"
        XCTAssertNil(SystemScheduleCancelRequest.parse(extra))
    }

    func testSharedContractVectorsCoverSwiftParsersAndEveryTerminalReceipt() throws {
        let vectors = try contractVectors()
        let createRequests = try XCTUnwrap(
            vectors["createRequests"] as? [[String: Any]]
        )
        XCTAssertEqual(createRequests.count, 2)
        XCTAssertEqual(
            createRequests.compactMap {
                SystemScheduleRequest.parse($0)?.title
            },
            ["Take medicine", "吃药 💊"]
        )

        let cancelRequests = try XCTUnwrap(
            vectors["cancelRequests"] as? [[String: Any]]
        )
        XCTAssertEqual(
            cancelRequests.compactMap {
                SystemScheduleCancelRequest.parse($0)?.purpose
            },
            [.user, .user]
        )

        let receiptVectors = try XCTUnwrap(
            vectors["receipts"] as? [[String: Any]]
        )
        var states: Set<SystemScheduleState> = []
        for vector in receiptVectors {
            let state = try XCTUnwrap(
                (vector["state"] as? String).flatMap(SystemScheduleState.init)
            )
            let kind = try XCTUnwrap(
                (vector["kind"] as? String).flatMap(SystemScheduleKind.init)
            )
            let authorization = try XCTUnwrap(
                (vector["authorization"] as? String)
                    .flatMap(SystemScheduleAuthorization.init)
            )
            let errorObject = vector["error"] as? [String: Any]
            let receipt = SystemScheduleReceipt(
                requestID: try XCTUnwrap(vector["requestId"] as? String),
                operationID: try XCTUnwrap(vector["operationId"] as? String),
                kind: kind,
                state: state,
                systemIdentifier: vector["systemIdentifier"] as? String,
                fireAt: try (vector["fireAt"] as? String).map(parseVectorDate),
                timeZoneIdentifier: vector["timeZone"] as? String,
                authorization: authorization,
                error: errorObject.map {
                    SystemScheduleErrorDetail(
                        code: $0["code"] as! String,
                        message: $0["message"] as! String
                    )
                }
            )
            XCTAssertEqual(
                try canonicalJSON(receipt.jsonObject),
                try canonicalJSON(vector)
            )
            states.insert(state)
        }
        XCTAssertEqual(
            states,
            [
                .scheduled,
                .userDenied,
                .permissionDenied,
                .unsupported,
                .failed,
                .expired,
                .staleContext,
                .cancelled,
            ]
        )
    }

    @MainActor
    func testIdentityComesFromCanonicalDespiteMissingInvalidOrWrongPreferences() throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let identifier = try XCTUnwrap(store.installationID)
        let suite = "I3Identity.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let request = makeRequest()
        let original = cleanupPendingRecord(request: request, owner: owner,
            systemIdentifier: "preserved-system-id", updatedAt: now)
        XCTAssertTrue(store.save(original))
        let lifecycles: [StoredSystemSchedule.Lifecycle] = [
            .reserved, .creatingUnknown, .managedScheduled, .managedCleanupPending,
            .detachedRetained, .detachedCleanupPending, .closedNoItem, .closedRemoved,
            .detachedCleaned, .detachedAbsent,
        ]
        let history = lifecycles.enumerated().map { index, lifecycle in
            boundaryRecord(owner: owner, operationID: "history-\(index)", lifecycle: lifecycle)
        }
        for record in history { XCTAssertTrue(store.save(record)) }
        for value in [nil, "invalid", UUID().uuidString, 42] as [Any?] {
            defaults.set(value, forKey: SystemScheduleDeviceIdentity.legacyKey)
            let reopened = FileSystemSystemScheduleStore(
                fileURL: directory.appendingPathComponent("ledger.json"),
                legacyEvidence: SystemScheduleDeviceIdentity.legacyEvidence(defaults: defaults))
            XCTAssertEqual(reopened.installationID, identifier)
            XCTAssertEqual(reopened.record(operationID: request.operationID,
                instanceID: request.instanceID, owner: owner), original)
            XCTAssertTrue(reopened.isActive(owner: owner))
            for record in history {
                XCTAssertEqual(reopened.record(operationID: record.operationID,
                    instanceID: record.intent.instanceID, owner: owner), record)
            }
        }
    }

    @MainActor
    func testBootstrapWithholdsUncommittedIdentityAcrossEveryWriterPhaseAndColdOpen() throws {
        for phase in [FaultingSystemScheduleFileIO.Checkpoint.beforeFileSync,
                      .beforeRename, .beforeDirectorySync, .beforeParentDirectorySync] {
            let directory = FileManager.default.temporaryDirectory
                .appendingPathComponent("I3Bootstrap.\(UUID().uuidString)", isDirectory: true)
            defer { try? FileManager.default.removeItem(at: directory) }
            let url = directory.appendingPathComponent("ledger.json")
            var failing = true
            let store = FileSystemSystemScheduleStore(fileURL: url, fileIO: FaultingSystemScheduleFileIO(checkpoint: {
                if $0 == phase && failing { throw CocoaError(.fileWriteUnknown) }
            }))
            XCTAssertEqual(store.persistenceState, .writeFailed)
            XCTAssertNil(store.installationID)
            XCTAssertNil(store.managementOwner(accountID: "account-1"))
            let visibleID = (try? Data(contentsOf: url)).flatMap {
                (try? JSONSerialization.jsonObject(with: $0) as? [String: Any])?["installationID"] as? String
            }
            failing = false
            XCTAssertTrue(store.retryCommit())
            let identifier = try XCTUnwrap(store.installationID)
            if let visibleID { XCTAssertEqual(identifier, visibleID) }
            let failedColdOpen = FileSystemSystemScheduleStore(fileURL: url, fileIO: FaultingSystemScheduleFileIO(checkpoint: {
                if $0 == .beforeColdOpenSync { throw CocoaError(.fileWriteUnknown) }
            }))
            XCTAssertEqual(failedColdOpen.persistenceState, .writeFailed)
            XCTAssertNil(failedColdOpen.installationID)
            XCTAssertFalse(failedColdOpen.retryCommit())
            let reopened = FileSystemSystemScheduleStore(fileURL: url)
            XCTAssertEqual(reopened.installationID, identifier)
            XCTAssertEqual(reopened.persistenceState, .ready)
        }
    }

    @MainActor
    func testUniqueV1MigrationPreservesAllLifecyclesAndImmutableProvenance() throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let url = directory.appendingPathComponent("ledger.json")
        let identifier = try XCTUnwrap(store.installationID)
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let lifecycles: [StoredSystemSchedule.Lifecycle] = [
            .reserved, .creatingUnknown, .managedScheduled, .managedCleanupPending,
            .detachedRetained, .detachedCleanupPending, .closedNoItem, .closedRemoved,
            .detachedCleaned, .detachedAbsent,
        ]
        let records = lifecycles.enumerated().map { index, lifecycle in
            boundaryRecord(owner: owner, operationID: "op-\(index)", lifecycle: lifecycle)
        }
        let legacyURL = directory.appendingPathComponent("system-schedule-ledger-\(identifier)-v1.json")
        let original = try legacyBytes(owner: owner, records: records)
        try original.write(to: legacyURL)
        try FileManager.default.removeItem(at: url)
        var migrationFailure = true
        let interrupted = FileSystemSystemScheduleStore(fileURL: url,
            fileIO: FaultingSystemScheduleFileIO(beforeRename: { if migrationFailure { throw CocoaError(.fileWriteUnknown) } }))
        XCTAssertEqual(interrupted.persistenceState, .writeFailed)
        XCTAssertNil(interrupted.installationID)
        migrationFailure = false
        try (original + Data(" ".utf8)).write(to: legacyURL)
        XCTAssertFalse(interrupted.retryCommit(), "retry must recheck the immutable source")
        XCTAssertNil(interrupted.installationID)
        XCTAssertFalse(FileManager.default.fileExists(atPath: url.path))
        try original.write(to: legacyURL)
        XCTAssertTrue(interrupted.retryCommit())
        XCTAssertEqual(interrupted.installationID, identifier)
        let migrated = FileSystemSystemScheduleStore(fileURL: url, legacyEvidence: .present)
        XCTAssertEqual(migrated.installationID, identifier)
        XCTAssertTrue(migrated.isActive(owner: owner))
        for record in records {
            XCTAssertEqual(migrated.record(operationID: record.operationID,
                instanceID: record.intent.instanceID, owner: owner), record)
        }
        XCTAssertEqual(try Data(contentsOf: legacyURL), original)
        let canonical = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any]
        XCTAssertEqual((canonical?["migration"] as? [String: Any])?["filename"] as? String,
                       legacyURL.lastPathComponent)
        XCTAssertEqual(FileSystemSystemScheduleStore(fileURL: url).installationID, identifier)
        try (original + Data(" ".utf8)).write(to: legacyURL)
        let changed = FileSystemSystemScheduleStore(fileURL: url)
        XCTAssertEqual(changed.persistenceState, .unavailable)
        XCTAssertNil(changed.installationID)
        try original.write(to: legacyURL)
        let extra = directory.appendingPathComponent("system-schedule-ledger-\(UUID().uuidString)-v1.json")
        try original.write(to: extra)
        XCTAssertEqual(FileSystemSystemScheduleStore(fileURL: url).persistenceState, .unavailable)
        try FileManager.default.removeItem(at: extra)
        try FileManager.default.removeItem(at: legacyURL)
        let canonicalBytes = try Data(contentsOf: url)
        let sourceAbsent = FileSystemSystemScheduleStore(fileURL: url)
        XCTAssertEqual(sourceAbsent.persistenceState, .ready)
        XCTAssertEqual(sourceAbsent.installationID, identifier)
        XCTAssertTrue(sourceAbsent.isActive(owner: owner))
        for record in records {
            XCTAssertEqual(sourceAbsent.record(operationID: record.operationID,
                instanceID: record.intent.instanceID, owner: owner), record)
        }
        XCTAssertTrue(sourceAbsent.retryCommit())
        XCTAssertEqual(try Data(contentsOf: url), canonicalBytes,
                       "source absence must not rewrite canonical provenance")
        let manager = BoundaryListingFileManager()
        manager.failListing = true
        let listingFailed = FileSystemSystemScheduleStore(fileURL: url, fileManager: manager)
        XCTAssertEqual(listingFailed.persistenceState, .unavailable)
        XCTAssertNil(listingFailed.installationID)
        XCTAssertFalse(listingFailed.retryCommit())
        XCTAssertEqual(try Data(contentsOf: url), canonicalBytes)
        let valid = try XCTUnwrap(canonical)
        let provenance = try XCTUnwrap(valid["migration"] as? [String: Any])
        for (key, value) in [
            ("filename", "system-schedule-ledger-default-v1.json"),
            ("filename", "system-schedule-ledger-\(UUID().uuidString)-v1.json"),
            ("fingerprint", String(repeating: "a", count: 63)),
            ("fingerprint", String(repeating: "G", count: 64)),
        ] {
            var invalid = valid
            var invalidProvenance = provenance
            invalidProvenance[key] = value
            invalid["migration"] = invalidProvenance
            try JSONSerialization.data(withJSONObject: invalid).write(to: url)
            let rejected = FileSystemSystemScheduleStore(fileURL: url)
            XCTAssertEqual(rejected.persistenceState, .unavailable, "\(key)=\(value)")
            XCTAssertNil(rejected.installationID)
        }
        try canonicalBytes.write(to: url)
        XCTAssertEqual(FileSystemSystemScheduleStore(fileURL: url).installationID, identifier)
    }

    @MainActor
    func testAmbiguousLegacyAndPreferenceOnlyEvidenceNeverInitializeOrOverwrite() throws {
        for scenario in ["pref-only", "default", "invalid-name", "corrupt", "future", "multiple", "unreadable", "namespace-not-file", "directory-unreadable", "listing-error"] {
            let directory = FileManager.default.temporaryDirectory
                .appendingPathComponent("I3Ambiguous.\(UUID().uuidString)", isDirectory: true)
            defer { try? FileManager.default.removeItem(at: directory) }
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            let url = directory.appendingPathComponent("ledger.json")
            let legacy = directory.appendingPathComponent("system-schedule-ledger-\(UUID().uuidString.lowercased())-v1.json")
            let bytes = try legacyBytes(owner: nil, records: [])
            switch scenario {
            case "default", "invalid-name":
                try bytes.write(to: directory.appendingPathComponent("system-schedule-ledger-\(scenario)-v1.json"))
            case "corrupt": try Data("bad".utf8).write(to: legacy)
            case "future": try Data("{\"version\":99,\"records\":[]}".utf8).write(to: legacy)
            case "multiple":
                try bytes.write(to: legacy)
                try bytes.write(to: directory.appendingPathComponent("system-schedule-ledger-\(UUID().uuidString)-v1.json"))
            case "unreadable":
                try bytes.write(to: legacy)
                try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: legacy.path)
            case "namespace-not-file":
                try FileManager.default.createDirectory(at: legacy, withIntermediateDirectories: false)
            case "directory-unreadable":
                try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: directory.path)
            default: break
            }
            let manager = BoundaryListingFileManager()
            manager.failListing = scenario == "listing-error"
            let store = FileSystemSystemScheduleStore(fileURL: url, fileManager: manager,
                legacyEvidence: scenario == "pref-only" ? .present : .absent)
            XCTAssertEqual(store.persistenceState, .unavailable, scenario)
            XCTAssertNil(store.installationID, scenario)
            XCTAssertNil(store.managementOwner(accountID: "account-1"), scenario)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
            XCTAssertFalse(FileManager.default.fileExists(atPath: url.path), scenario)
            if scenario == "corrupt" { XCTAssertEqual(try Data(contentsOf: legacy), Data("bad".utf8)) }
        }
    }

    @MainActor
    func testFirstUseAndErasureUseTheSamePolicyWithoutDiscoveringUnknownSystemItems() throws {
        let (directory, first) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let originalID = try XCTUnwrap(first.installationID)
        let platform = SystemSchedulePlatformSpy()
        let firstCoordinator = SystemScheduleCoordinator(platform: platform, store: first)
        XCTAssertNotNil(firstCoordinator.managementOwner(accountID: "account-1"))
        // Simulate total erasure of this test-owned namespace, not data loss
        // detection or a physical power interruption.
        try FileManager.default.removeItem(at: directory)
        let replacement = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
        let replacementCoordinator = SystemScheduleCoordinator(platform: platform, store: replacement)
        XCTAssertNotEqual(replacement.installationID, originalID)
        XCTAssertNotNil(replacementCoordinator.managementOwner(accountID: "account-1"))
        XCTAssertEqual(platform.existenceCalls, 0)
        XCTAssertEqual(platform.scheduleCalls, 0)
        XCTAssertEqual(platform.cancelCalls, 0)
    }

    @MainActor
    func testEveryNoEffectTerminalFailureSurvivesRetryCancelAndCoordinatorRecreation() async throws {
        let outcomes: [(SystemScheduleState, String)] = [
            (.userDenied, "user_denied"), (.expired, "expired"),
            (.failed, "fire_time_in_past"), (.staleContext, "stale_context"),
        ]
        for (state, code) in outcomes {
            let (directory, initial) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let url = directory.appendingPathComponent("ledger.json")
            let identifier = initial.installationID
            let owner = try XCTUnwrap(initial.managementOwner(accountID: "account-1"))
            let context = makeContext(owner: owner)
            let platform = SystemSchedulePlatformSpy()
            var failing = false
            let store = FileSystemSystemScheduleStore(fileURL: url, fileIO: FaultingSystemScheduleFileIO(checkpoint: {
                if failing && $0 == .beforeDirectorySync { throw CocoaError(.fileWriteUnknown) }
            }))
            let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
            XCTAssertNil(coordinator.prepare(makeRequest(), context: context))
            failing = true
            let failed = coordinator.finishWithoutEffect(makeRequest(), context: context,
                state: state, code: code, message: "No effect terminal")
            XCTAssertEqual(failed.error?.code, "local_state_write_failed", code)
            XCTAssertNotNil(failed.systemIdentifier)
            XCTAssertEqual(store.installationID, identifier)
            let recreated = SystemScheduleCoordinator(platform: platform, store: store)
            let retry = recreated.prepare(makeRequest(requestID: "retry"), context: context)
            XCTAssertEqual(retry?.requestID, "retry")
            XCTAssertEqual(retry?.error?.code, "local_state_write_failed", code)
            let cancel = await recreated.cancel(makeCancelRequest(requestID: "cancel"), context: context,
                stillCurrent: { true })
            XCTAssertEqual(cancel.error?.code, "local_state_write_failed", code)
            XCTAssertEqual(cancel.systemIdentifier, failed.systemIdentifier)
            let coldFailed = FileSystemSystemScheduleStore(fileURL: url, fileIO: FaultingSystemScheduleFileIO(checkpoint: {
                if $0 == .beforeDirectorySync { throw CocoaError(.fileWriteUnknown) }
            }))
            let coldCoordinator = SystemScheduleCoordinator(platform: platform, store: coldFailed)
            XCTAssertEqual(coldCoordinator.prepare(makeRequest(), context: context)?.error?.code,
                           "local_state_write_failed", code)
            failing = false
            let recovered = recreated.prepare(makeRequest(requestID: "recovered"), context: context)
            XCTAssertEqual(recovered?.state, state, code)
            XCTAssertEqual(recovered?.error?.code, code)
            XCTAssertEqual(recreated.prepare(makeRequest(requestID: "again"), context: context)?.state, state)
            let completedCancel = await recreated.cancel(makeCancelRequest(), context: context,
                stillCurrent: { true })
            XCTAssertEqual(completedCancel.state, .cancelled)
            XCTAssertEqual(platform.scheduleCalls, 0)
            XCTAssertEqual(platform.cancelCalls, 0)
            XCTAssertEqual(FileSystemSystemScheduleStore(fileURL: url).installationID, identifier)
        }
    }

    @MainActor
    func testReservedCancelAndPlatformNoEffectFailuresUseTheSameCommitBarrier() async throws {
        for scenario in ["reserved-cancel", "permission", "unsupported", "platform-failed", "absent"] {
            let (directory, initial) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let owner = try XCTUnwrap(initial.managementOwner(accountID: "account-1"))
            let context = makeContext(owner: owner)
            let platform = SystemSchedulePlatformSpy()
            var failing = false
            let store = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"),
                fileIO: FaultingSystemScheduleFileIO(checkpoint: { if failing && $0 == .beforeDirectorySync { throw CocoaError(.fileWriteUnknown) } }))
            let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
            XCTAssertNil(coordinator.prepare(makeRequest(), context: context))
            if scenario == "absent" {
                XCTAssertTrue(store.save(boundaryRecord(owner: owner, operationID: makeRequest().operationID,
                                                       lifecycle: .creatingUnknown)))
                platform.existenceResults = [.absentConclusive(.authorized)]
                failing = true
            } else if scenario != "reserved-cancel" {
                switch scenario {
                case "permission": platform.scheduleResult = .failure(.permissionDenied(.denied))
                case "unsupported": platform.scheduleResult = .failure(.unsupported)
                default: platform.scheduleResult = .failure(.failed(code: "no_item", message: "No effect"))
                }
                platform.onBeforeScheduleWrite = { failing = true }
            } else { failing = true }
            let first: SystemScheduleReceipt
            if scenario == "reserved-cancel" {
                first = await coordinator.cancel(makeCancelRequest(), context: context, stillCurrent: { true })
            } else {
                first = await coordinator.schedule(makeRequest(), context: context,
                    creationFence: { nil }, postWriteFence: { nil })
            }
            XCTAssertEqual(first.error?.code, "local_state_write_failed", scenario)
            XCTAssertNotNil(first.systemIdentifier, scenario)
            XCTAssertEqual(coordinator.prepare(makeRequest(), context: context)?.error?.code,
                           "local_state_write_failed", scenario)
            let cancelled = await coordinator.cancel(makeCancelRequest(), context: context, stillCurrent: { true })
            XCTAssertEqual(cancelled.error?.code, "local_state_write_failed", scenario)
            failing = false
            let recovered = await coordinator.cancel(makeCancelRequest(), context: context, stillCurrent: { true })
            XCTAssertEqual(recovered.state, .cancelled, scenario)
            XCTAssertTrue(platform.systemItems.isEmpty, scenario)
            XCTAssertEqual(platform.cancelCalls, 0, scenario)
        }
    }

    @MainActor
    func testColdOpenFailureThenLogoutNeverDeletesPreviouslyCompletedSystemItem() async throws {
        for history in ["acknowledged", "failed-visible", "in-flight"] {
            let (directory, _) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let url = directory.appendingPathComponent("ledger.json")
            var promotionFailing = false
            let initial = FileSystemSystemScheduleStore(fileURL: url, fileIO: FaultingSystemScheduleFileIO(checkpoint: {
                if promotionFailing && $0 == .beforeDirectorySync { throw CocoaError(.fileWriteUnknown) }
            }))
            let owner = try XCTUnwrap(initial.managementOwner(accountID: "account-1"))
            let request = makeRequest()
            let platform = SystemSchedulePlatformSpy()
            let previous = SystemScheduleCoordinator(platform: platform, store: initial, now: { self.now })
            platform.onScheduleWrite = { promotionFailing = history == "failed-visible" }
            let scheduled = await previous.schedule(request, context: makeContext(owner: owner),
                creationFence: { nil }, postWriteFence: { nil })
            XCTAssertEqual(scheduled.state, history == "failed-visible" ? .failed : .scheduled, history)
            XCTAssertEqual(scheduled.error?.code,
                           history == "failed-visible" ? "local_state_write_failed" : nil, history)
            if history == "in-flight" {
                // A crash image explicitly persisted before effect completion.
                var record = try XCTUnwrap(initial.record(operationID: request.operationID,
                    instanceID: request.instanceID, owner: owner))
                record.lifecycle = .creatingUnknown
                record.createState = nil
                XCTAssertTrue(initial.save(record))
            }
            var failing = true
            let reopened = FileSystemSystemScheduleStore(fileURL: url,
                fileIO: FaultingSystemScheduleFileIO(checkpoint: { if failing && $0 == .beforeDirectorySync { throw CocoaError(.fileWriteUnknown) } }))
            XCTAssertEqual(reopened.persistenceState, .writeFailed)
            XCTAssertNil(reopened.installationID)
            let coordinator = SystemScheduleCoordinator(platform: platform, store: reopened, now: { self.now })
            XCTAssertFalse(coordinator.detachActiveOwner(), history)
            XCTAssertFalse(coordinator.isActive(owner: owner), history)
            for _ in 0..<2 {
                await coordinator.retryPendingCleanup()
                XCTAssertNil(coordinator.managementOwner(accountID: "account-2"), history)
                XCTAssertEqual(coordinator.prepare(request, context: makeContext(owner: owner))?.error?.code,
                               "local_state_write_failed", history)
                XCTAssertEqual(platform.cancelWriteCalls, 0, history)
                XCTAssertEqual(platform.systemItems.count, 1, history)
                XCTAssertEqual(reopened.record(operationID: request.operationID,
                    instanceID: request.instanceID, owner: owner)?.lifecycle,
                    history == "in-flight" ? .creatingUnknown : .managedScheduled, history)
            }
            failing = false
            await coordinator.retryPendingCleanup()
            let expected: StoredSystemSchedule.Lifecycle =
                history == "in-flight" ? .detachedCleaned : .detachedRetained
            XCTAssertEqual(reopened.record(operationID: request.operationID,
                instanceID: request.instanceID, owner: owner)?.lifecycle, expected, history)
            XCTAssertEqual(platform.cancelWriteCalls, history == "in-flight" ? 1 : 0, history)
            XCTAssertEqual(platform.systemItems.count, history == "in-flight" ? 0 : 1, history)
            let again = FileSystemSystemScheduleStore(fileURL: url)
            XCTAssertFalse(again.isActive(owner: owner), history)
            let next = try XCTUnwrap(again.managementOwner(accountID: "account-2"))
            XCTAssertNotEqual(next, owner)
            XCTAssertEqual(again.record(operationID: request.operationID,
                instanceID: request.instanceID, owner: owner)?.lifecycle, expected, history)
            await coordinator.retryPendingCleanup()
            XCTAssertEqual(platform.scheduleWriteCalls, 1, history)
            XCTAssertEqual(platform.cancelWriteCalls, history == "in-flight" ? 1 : 0, history)
        }
    }

    @MainActor
    func testLogoutWithoutReadableImageBlocksOwnersUntilRecoveredDetachCommits() async throws {
        // No decoded image exists when logout arrives. Previously that event
        // was forgotten, allowing retry to hand out the original active epoch.
        // Cover both failed directory enumeration and unreadable canonical.
        for failure in ["listing", "read"] {
            let (directory, initial) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let url = directory.appendingPathComponent("ledger.json")
            let owner = try XCTUnwrap(initial.managementOwner(accountID: "account-1"))
            let request = makeRequest()
            let platform = SystemSchedulePlatformSpy()
            let coordinator = SystemScheduleCoordinator(platform: platform, store: initial, now: { self.now })
            let scheduled = await coordinator.schedule(request, context: makeContext(owner: owner),
                creationFence: { nil }, postWriteFence: { nil })
            XCTAssertEqual(scheduled.state, .scheduled)
            let manager = BoundaryListingFileManager()
            manager.failListing = failure == "listing"
            if failure == "read" {
                try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: url.path)
            }
            var failWrite = true
            let store = FileSystemSystemScheduleStore(fileURL: url, fileManager: manager,
                fileIO: FaultingSystemScheduleFileIO(fileManager: manager, checkpoint: {
                    if failWrite && $0 == .beforeFileSync { throw CocoaError(.fileWriteUnknown) }
                }))
            XCTAssertEqual(store.persistenceState, .unavailable, failure)
            XCTAssertNil(store.record(operationID: request.operationID,
                                      instanceID: request.instanceID, owner: owner), failure)
            XCTAssertFalse(store.detachActiveOwner(), failure)
            XCTAssertNil(store.managementOwner(accountID: "account-1"), failure)
            XCTAssertNil(store.managementOwner(accountID: "account-2"), failure)
            manager.failListing = false
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
            // Reading the image is now possible, but detach still cannot
            // commit. Neither account may bypass that separate write barrier.
            XCTAssertNil(store.managementOwner(accountID: "account-1"), failure)
            XCTAssertNil(store.managementOwner(accountID: "account-2"), failure)
            XCTAssertFalse(store.isActive(owner: owner), failure)
            failWrite = false
            XCTAssertTrue(store.retryCommit(), failure)
            XCTAssertEqual(store.record(operationID: request.operationID,
                instanceID: request.instanceID, owner: owner)?.lifecycle, .detachedRetained, failure)
            let next = try XCTUnwrap(store.managementOwner(accountID: "account-2"))
            XCTAssertNotEqual(next, owner, failure)
            XCTAssertTrue(store.retryCommit(), failure)
            XCTAssertTrue(store.isActive(owner: next), "Consumed logout must not detach a later account.")
            XCTAssertEqual(platform.cancelWriteCalls, 0, failure)
        }
    }

    @MainActor
    func testOwnerFailureAndLogoutDoNotPromoteUncommittedManagedSuccess() async throws {
        let (directory, initial) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let url = directory.appendingPathComponent("ledger.json")
        let identifier = initial.installationID
        var failing = false
        let store = FileSystemSystemScheduleStore(fileURL: url, fileIO: FaultingSystemScheduleFileIO(checkpoint: {
            if failing && $0 == .beforeDirectorySync { throw CocoaError(.fileWriteUnknown) }
        }))
        failing = true
        XCTAssertNil(store.managementOwner(accountID: "account-1"))
        XCTAssertEqual(store.persistenceState, .writeFailed)
        XCTAssertEqual(store.installationID, identifier)
        failing = false
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let platform = SystemSchedulePlatformSpy()
        platform.onBeforeScheduleWrite = { failing = true }
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        let request = makeRequest()
        let failed = await coordinator.schedule(request, context: makeContext(owner: owner),
            creationFence: { nil }, postWriteFence: { nil })
        XCTAssertEqual(failed.error?.code, "local_state_write_failed")
        XCTAssertEqual(store.record(operationID: request.operationID,
            instanceID: request.instanceID, owner: owner)?.lifecycle, .managedScheduled)
        XCTAssertFalse(coordinator.detachActiveOwner())
        XCTAssertFalse(store.isActive(owner: owner), "revocation is immediate even if commit fails")
        XCTAssertEqual(store.record(operationID: request.operationID,
            instanceID: request.instanceID, owner: owner)?.lifecycle, .detachedCleanupPending)
        XCTAssertNil(coordinator.managementOwner(accountID: "account-1"))
        failing = false
        await coordinator.retryPendingCleanup()
        XCTAssertEqual(platform.scheduleWriteCalls, 1)
        XCTAssertEqual(platform.cancelWriteCalls, 1)
        let replacementOwner = try XCTUnwrap(coordinator.managementOwner(accountID: "account-1"))
        XCTAssertNotEqual(replacementOwner, owner)
        XCTAssertEqual(store.record(operationID: request.operationID,
            instanceID: request.instanceID, owner: owner)?.lifecycle, .detachedCleaned)
    }

    private func legacyBytes(owner: SystemScheduleManagementOwner?, records: [StoredSystemSchedule]) throws -> Data {
        struct Fixture: Encodable {
            let version = 1
            let activeOwner: SystemScheduleManagementOwner?
            let records: [StoredSystemSchedule]
        }
        return try JSONEncoder().encode(Fixture(activeOwner: owner, records: records))
    }

    private func boundaryRecord(owner: SystemScheduleManagementOwner, operationID: String,
                                lifecycle: StoredSystemSchedule.Lifecycle) -> StoredSystemSchedule {
        let request = makeRequest(operationID: operationID)
        let effect = [.creatingUnknown, .managedScheduled, .managedCleanupPending,
                      .detachedRetained, .detachedCleanupPending].contains(lifecycle)
        return StoredSystemSchedule(operationID: operationID, owner: owner,
            intent: StoredSystemScheduleIntent(request: request), systemIdentifier: "system-\(operationID)",
            authorization: .authorized, lifecycle: lifecycle, effectMayExist: effect, generation: 1,
            createState: lifecycle == .managedScheduled ? .scheduled : nil, lastError: nil, updatedAt: now)
    }

    @MainActor
    func testLiveCapabilitiesExposeEverySupportedKindForThisOS() {
        let capabilities = LiveSystemSchedulePlatform().capabilities()
        if #available(iOS 26.0, *) {
            XCTAssertTrue(capabilities.alarmKitAvailable)
            XCTAssertEqual(capabilities.supportedKinds, [.alarm, .reminder])
        } else {
            XCTAssertFalse(capabilities.alarmKitAvailable)
            XCTAssertEqual(capabilities.alarmAuthorization, .unsupported)
            XCTAssertEqual(capabilities.supportedKinds, [.reminder])
        }
        XCTAssertTrue(capabilities.remindersAvailable)
        let expectedReminderAuthorization: SystemScheduleAuthorization
        switch EKEventStore.authorizationStatus(for: .reminder) {
        case .notDetermined: expectedReminderAuthorization = .notDetermined
        case .restricted, .writeOnly: expectedReminderAuthorization = .restricted
        case .denied: expectedReminderAuthorization = .denied
        case .fullAccess: expectedReminderAuthorization = .authorized
        @unknown default: expectedReminderAuthorization = .unsupported
        }
        XCTAssertEqual(capabilities.remindersAuthorization, expectedReminderAuthorization)
    }

    @MainActor
    func testReminderDispatchReachesTheEventKitAuthorityFenceWithoutAnOSWrite() async {
        let eventStore = ScheduleEventStoreWithoutOSWrites()
        let platform = LiveSystemSchedulePlatform(eventStore: eventStore)
        let request = makeRequest(kind: .reminder)
        let identifier = platform.systemIdentifier(
            for: request,
            owner: makeContext().owner
        )

        let result = await platform.schedule(
            request,
            systemIdentifier: identifier,
            stillCurrent: { false }
        )

        guard case .failure(.staleContext) = result else {
            XCTFail("The reminder must reach the EventKit authority fence: \(result)")
            return
        }
        XCTAssertEqual(eventStore.calendarCalls, 0)
        XCTAssertEqual(eventStore.saveCalls, 0)
    }

    @MainActor
    func testCorruptAndFutureLocalStateFailClosedWithoutReplacement() async throws {
        for data in [
            Data("not-json".utf8),
            try JSONSerialization.data(
                withJSONObject: ["version": 99, "activeOwner": NSNull(), "records": []]
            ),
        ] {
            let directory = FileManager.default.temporaryDirectory.appendingPathComponent(
                "SystemScheduleCorruptTests.\(UUID().uuidString)",
                isDirectory: true
            )
            defer { try? FileManager.default.removeItem(at: directory) }
            try FileManager.default.createDirectory(
                at: directory,
                withIntermediateDirectories: true
            )
            let fileURL = directory.appendingPathComponent("ledger.json")
            try data.write(to: fileURL)
            let platform = SystemSchedulePlatformSpy()
            let coordinator = SystemScheduleCoordinator(
                platform: platform,
                store: FileSystemSystemScheduleStore(fileURL: fileURL)
            )

            let receipt = await coordinator.schedule(
                makeRequest(),
                context: makeContext(),
                creationFence: { nil },
                postWriteFence: { nil }
            )

            XCTAssertEqual(receipt.state, .failed)
            XCTAssertEqual(receipt.error?.code, "local_state_unavailable")
            XCTAssertEqual(platform.scheduleCalls, 0)
            XCTAssertEqual(try Data(contentsOf: fileURL), data)
        }
    }

    @MainActor
    func testSameOperationIDIsScopedByInstance() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        let firstRequest = makeRequest(instanceID: "instance-1")
        let secondRequest = makeRequest(
            requestID: "request-2",
            instanceID: "instance-2"
        )

        let first = await coordinator.schedule(
            firstRequest,
            context: makeContext(owner: owner, instanceID: "instance-1"),
            creationFence: { nil },
            postWriteFence: { nil }
        )
        let second = await coordinator.schedule(
            secondRequest,
            context: makeContext(owner: owner, instanceID: "instance-2"),
            creationFence: { nil },
            postWriteFence: { nil }
        )

        XCTAssertEqual(first.state, .scheduled)
        XCTAssertEqual(second.state, .scheduled)
        XCTAssertNotEqual(first.systemIdentifier, second.systemIdentifier)
        XCTAssertEqual(platform.scheduleWriteCalls, 2)
        XCTAssertEqual(
            store.record(
                operationID: firstRequest.operationID,
                instanceID: firstRequest.instanceID,
                owner: owner
            )?.systemIdentifier,
            first.systemIdentifier
        )
        XCTAssertEqual(
            store.record(
                operationID: secondRequest.operationID,
                instanceID: secondRequest.instanceID,
                owner: owner
            )?.systemIdentifier,
            second.systemIdentifier
        )
    }

    @MainActor
    func testUserCancelTargetsTheExactInstanceRecord() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let firstRequest = makeRequest(instanceID: "instance-1")
        let secondRequest = makeRequest(
            requestID: "request-2",
            instanceID: "instance-2"
        )
        let platform = SystemSchedulePlatformSpy()
        let firstIdentifier = platform.systemIdentifier(
            for: firstRequest,
            owner: owner
        )
        let secondIdentifier = platform.systemIdentifier(
            for: secondRequest,
            owner: owner
        )
        XCTAssertTrue(
            store.save(
                cleanupPendingRecord(
                    request: firstRequest,
                    owner: owner,
                    systemIdentifier: firstIdentifier,
                    updatedAt: now
                )
            )
        )
        XCTAssertTrue(
            store.save(
                cleanupPendingRecord(
                    request: secondRequest,
                    owner: owner,
                    systemIdentifier: secondIdentifier,
                    updatedAt: now.addingTimeInterval(1)
                )
            )
        )
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        let receipt = await coordinator.cancel(
            makeCancelRequest(),
            context: makeContext(owner: owner, instanceID: "instance-1"),
            stillCurrent: { true }
        )

        XCTAssertEqual(receipt.state, .cancelled)
        XCTAssertEqual(platform.cancelSystemIdentifiers.last, firstIdentifier)
        XCTAssertEqual(
            store.record(
                operationID: firstRequest.operationID,
                instanceID: firstRequest.instanceID,
                owner: owner
            )?.lifecycle,
            .closedRemoved
        )
        XCTAssertEqual(
            store.record(
                operationID: secondRequest.operationID,
                instanceID: secondRequest.instanceID,
                owner: owner
            )?.lifecycle,
            .managedCleanupPending
        )
    }

    // I3 review E1: the reservation crosses a real file durability barrier before OS work.
    @MainActor
    func testReservationIsDurableBeforeThePlatformWrite() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let request = makeRequest()
        let platform = SystemSchedulePlatformSpy()
        platform.onScheduleWrite = {
            let reopened = FileSystemSystemScheduleStore(
                fileURL: directory.appendingPathComponent("ledger.json")
            )
            let record = reopened.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )
            XCTAssertEqual(record?.lifecycle, .creatingUnknown)
            XCTAssertTrue(record?.effectMayExist == true)
            XCTAssertEqual(
                record?.systemIdentifier,
                platform.systemIdentifier(for: request, owner: owner)
            )
        }
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        let receipt = await coordinator.schedule(
            request,
            context: context,
            creationFence: { nil },
            postWriteFence: { nil }
        )

        XCTAssertEqual(receipt.state, .scheduled)
        XCTAssertEqual(platform.scheduleWriteCalls, 1)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .managedScheduled
        )
    }

    // I3 review E1: a crash before rename leaves the previous committed ledger intact.
    @MainActor
    func testInterruptedPreRenameWritePreservesThePreviousLedger() throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let request = makeRequest()
        let original = StoredSystemSchedule(
            operationID: request.operationID,
            owner: owner,
            intent: StoredSystemScheduleIntent(request: request),
            systemIdentifier: "system-1",
            authorization: .authorized,
            lifecycle: .reserved,
            effectMayExist: false,
            generation: 1,
            createState: nil,
            lastError: nil,
            updatedAt: now
        )
        XCTAssertTrue(store.save(original))

        let interrupted = FileSystemSystemScheduleStore(
            fileURL: directory.appendingPathComponent("ledger.json"),
            fileIO: FaultingSystemScheduleFileIO(beforeRename: {
                throw NSError(domain: "intentional-pre-rename", code: 1)
            })
        )
        var changed = original
        changed.lifecycle = .managedScheduled
        changed.effectMayExist = true
        changed.generation += 1
        XCTAssertFalse(interrupted.save(changed))

        let reopened = FileSystemSystemScheduleStore(
            fileURL: directory.appendingPathComponent("ledger.json")
        )
        XCTAssertEqual(
            reopened.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            ),
            original
        )
    }

    @MainActor
    func testConfirmedAccountMatchDoesNotDetachThePersistedOwner() throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let request = makeRequest()
        let record = StoredSystemSchedule(
            operationID: request.operationID,
            owner: owner,
            intent: StoredSystemScheduleIntent(request: request),
            systemIdentifier: "system-1",
            authorization: .authorized,
            lifecycle: .managedScheduled,
            effectMayExist: true,
            generation: 1,
            createState: .scheduled,
            lastError: nil,
            updatedAt: now
        )
        XCTAssertTrue(store.save(record))
        let ledgerURL = directory.appendingPathComponent("ledger.json")
        let committed = try Data(contentsOf: ledgerURL)

        XCTAssertTrue(
            store.detachActiveOwner(unlessAccountID: "account-1")
        )
        XCTAssertTrue(store.isActive(owner: owner))
        XCTAssertEqual(try Data(contentsOf: ledgerURL), committed)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            ),
            record
        )
    }

    @MainActor
    func testDetachingTheActiveOwnerDoesNotRewritePriorSameAccountEpochs() throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let firstOwner = try XCTUnwrap(
            store.managementOwner(accountID: "account-1")
        )
        let firstRequest = makeRequest(operationID: "operation-first")
        let firstRecord = StoredSystemSchedule(
            operationID: firstRequest.operationID,
            owner: firstOwner,
            intent: StoredSystemScheduleIntent(request: firstRequest),
            systemIdentifier: "system-first",
            authorization: .authorized,
            lifecycle: .managedScheduled,
            effectMayExist: true,
            generation: 1,
            createState: .scheduled,
            lastError: nil,
            updatedAt: now
        )
        XCTAssertTrue(store.save(firstRecord))
        XCTAssertTrue(store.detachActiveOwner())
        let detachedFirst = try XCTUnwrap(
            store.record(
                operationID: firstRequest.operationID,
                instanceID: firstRequest.instanceID,
                owner: firstOwner
            )
        )

        let secondOwner = try XCTUnwrap(
            store.managementOwner(accountID: "account-1")
        )
        let secondRequest = makeRequest(operationID: "operation-second")
        let secondRecord = StoredSystemSchedule(
            operationID: secondRequest.operationID,
            owner: secondOwner,
            intent: StoredSystemScheduleIntent(request: secondRequest),
            systemIdentifier: "system-second",
            authorization: .authorized,
            lifecycle: .managedScheduled,
            effectMayExist: true,
            generation: 1,
            createState: .scheduled,
            lastError: nil,
            updatedAt: now
        )
        XCTAssertTrue(store.save(secondRecord))
        XCTAssertTrue(store.detachActiveOwner())

        XCTAssertEqual(
            store.record(
                operationID: firstRequest.operationID,
                instanceID: firstRequest.instanceID,
                owner: firstOwner
            ),
            detachedFirst
        )
        XCTAssertEqual(
            store.record(
                operationID: secondRequest.operationID,
                instanceID: secondRequest.instanceID,
                owner: secondOwner
            )?.lifecycle,
            .detachedRetained
        )
    }

    @MainActor
    func testScheduleAndUserCancellationAreIdempotent() async throws {
        for kind in SystemScheduleKind.allCases {
            let (directory, store) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
            let context = makeContext(owner: owner)
            let request = makeRequest(kind: kind)
            let platform = SystemSchedulePlatformSpy()
            platform.alarmAuthorization = kind == .alarm ? .authorized : .denied
            platform.remindersAuthorization = kind == .reminder ? .authorized : .denied
            let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

            let first = await coordinator.schedule(
                request,
                context: context,
                creationFence: { nil },
                postWriteFence: { nil }
            )
            XCTAssertEqual(first.state, .scheduled)
            XCTAssertEqual(first.kind, kind)
            XCTAssertEqual(platform.scheduleWriteCalls, 1)

            platform.alarmAuthorization = .denied
            platform.remindersAuthorization = .denied
            let retry = await coordinator.schedule(
                makeRequest(requestID: "request-2", kind: kind),
                context: makeContext(
                    owner: owner,
                    runtimeIdentity: context.runtimeIdentity + 1,
                    navigationEpoch: context.navigationEpoch + 1
                ),
                creationFence: { nil },
                postWriteFence: { nil }
            )
            XCTAssertEqual(retry.state, .scheduled)
            XCTAssertEqual(retry.requestID, "request-2")
            XCTAssertEqual(retry.systemIdentifier, first.systemIdentifier)
            XCTAssertEqual(retry.authorization, .denied)
            XCTAssertEqual(platform.scheduleWriteCalls, 1)

            platform.alarmAuthorization = kind == .alarm ? .authorized : .denied
            platform.remindersAuthorization = kind == .reminder ? .authorized : .denied
            let cancellation = makeCancelRequest(kind: kind)
            let cancelled = await coordinator.cancel(
                cancellation,
                context: context,
                stillCurrent: { true }
            )
            XCTAssertEqual(cancelled.state, .cancelled)
            XCTAssertEqual(cancelled.kind, kind)
            XCTAssertEqual(platform.cancelWriteCalls, 1)

            platform.alarmAuthorization = .denied
            platform.remindersAuthorization = .denied
            let repeated = await coordinator.cancel(
                makeCancelRequest(requestID: "cancel-2", kind: kind),
                context: context,
                stillCurrent: { true }
            )
            XCTAssertEqual(repeated.state, .cancelled)
            XCTAssertEqual(repeated.requestID, "cancel-2")
            XCTAssertEqual(repeated.authorization, .denied)
            XCTAssertEqual(platform.cancelWriteCalls, 1)
        }
    }

    // I3 review C2: detached cross-owner history blocks duplicate creation after relogin.
    @MainActor
    func testDetachIsPermanentAndReloginGetsANewOwnerEpoch() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let firstOwner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let firstContext = makeContext(owner: firstOwner)
        let request = makeRequest()
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        let scheduled = await coordinator.schedule(
            request,
            context: firstContext,
            creationFence: { nil },
            postWriteFence: { nil }
        )
        XCTAssertEqual(scheduled.state, .scheduled)

        coordinator.detachActiveOwner()
        let detached = try XCTUnwrap(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: firstOwner
            )
        )
        XCTAssertEqual(detached.lifecycle, .detachedRetained)

        var attemptedResurrection = detached
        attemptedResurrection.lifecycle = .managedScheduled
        XCTAssertFalse(store.save(attemptedResurrection))

        let secondOwner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        XCTAssertNotEqual(secondOwner.ownerEpoch, firstOwner.ownerEpoch)
        let secondContext = makeContext(owner: secondOwner)
        let retry = try XCTUnwrap(
            coordinator.prepare(
                makeRequest(requestID: "request-after-relogin"),
                context: secondContext
            )
        )
        XCTAssertEqual(retry.state, .scheduled)
        XCTAssertEqual(retry.systemIdentifier, scheduled.systemIdentifier)
        XCTAssertEqual(platform.scheduleWriteCalls, 1)
        XCTAssertNil(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: secondOwner
            )
        )
        let cancellation = await coordinator.cancel(
            makeCancelRequest(),
            context: secondContext,
            stillCurrent: { true }
        )
        XCTAssertEqual(cancellation.state, .failed)
        XCTAssertEqual(cancellation.error?.code, "item_not_found")
        await coordinator.retryPendingCleanup()
        let reopened = SystemScheduleCoordinator(platform: platform,
            store: FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json")))
        await reopened.retryPendingCleanup()
        XCTAssertEqual(platform.cancelWriteCalls, 0)
        XCTAssertTrue(platform.systemItems.contains(try XCTUnwrap(scheduled.systemIdentifier)))
        XCTAssertEqual(store.record(operationID: request.operationID, instanceID: request.instanceID,
            owner: firstOwner)?.lifecycle, .detachedRetained)

        XCTAssertNotEqual(
            platform.systemIdentifier(for: request, owner: firstOwner),
            platform.systemIdentifier(for: request, owner: secondOwner)
        )
    }

    @MainActor
    func testLogoutCreateCleanupFailureStaysDetachedAcrossReloginAndRetries() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let request = makeRequest()
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        platform.cancelResult = .failure(
            .failed(
                code: "cleanup_failed",
                message: "Cleanup failed.",
                systemIdentifier: platform.systemIdentifier(
                    for: request,
                    owner: owner
                ),
                effectMayExist: true
            )
        )
        platform.onScheduleWrite = {
            coordinator.detachActiveOwner()
        }

        let receipt = await coordinator.schedule(
            request,
            context: context,
            creationFence: {
                store.isActive(owner: owner) ? nil : .staleContext
            },
            postWriteFence: {
                store.isActive(owner: owner) ? nil : .staleContext
            }
        )

        XCTAssertEqual(receipt.state, .staleContext)
        XCTAssertEqual(platform.scheduleWriteCalls, 1)
        XCTAssertEqual(platform.cancelWriteCalls, 1)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .detachedCleanupPending
        )

        let newOwner = try XCTUnwrap(
            store.managementOwner(accountID: owner.accountID)
        )
        XCTAssertNotEqual(newOwner, owner)
        let newContext = makeContext(owner: newOwner)
        let retryRequest = makeRequest(requestID: "request-after-relogin")
        XCTAssertNil(coordinator.prepare(retryRequest, context: newContext))
        XCTAssertTrue(coordinator.requiresRecovery(retryRequest, context: newContext))
        let createRetry = await coordinator.schedule(retryRequest, context: newContext,
            creationFence: { nil }, postWriteFence: { nil })
        XCTAssertEqual(createRetry.state, .staleContext)
        XCTAssertEqual(createRetry.systemIdentifier, receipt.systemIdentifier)
        XCTAssertEqual(platform.scheduleWriteCalls, 1)
        XCTAssertNil(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: newOwner
            )
        )
        let userCancel = await coordinator.cancel(
            makeCancelRequest(requestID: "cancel-after-relogin"),
            context: newContext,
            stillCurrent: { true }
        )
        XCTAssertEqual(userCancel.error?.code, "item_not_found")
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .detachedCleanupPending
        )

        platform.cancelResult = .success(.authorized)
        await coordinator.retryPendingCleanup()
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .detachedCleaned
        )
    }

    // I3 review D1: pending create and user-cancel continuations derive from cleanup truth.
    @MainActor
    func testUserCancelWhilePlatformCreateIsInFlightRemovesTheCreatedItem() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let request = makeRequest()
        let platform = SystemSchedulePlatformSpy()
        platform.suspendScheduleAfterWrite = true
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        let entered = expectation(description: "create suspended")
        platform.onScheduleSuspended = { entered.fulfill() }
        let createTask = Task { @MainActor in
            await coordinator.schedule(
                request,
                context: context,
                creationFence: { nil },
                postWriteFence: { nil }
            )
        }
        await fulfillment(of: [entered], timeout: 3)
        let admitted = expectation(description: "both cancels admitted")
        admitted.expectedFulfillmentCount = 2
        var completions: [String] = []
        let cancels = ["cancel-one", "cancel-two"].map { id in
            Task { @MainActor in
                admitted.fulfill()
                let receipt = await coordinator.cancel(
                    makeCancelRequest(requestID: id), context: context, stillCurrent: { true }
                )
                completions.append(id)
                return receipt
            }
        }
        await fulfillment(of: [admitted], timeout: 3)
        XCTAssertTrue(completions.isEmpty)
        XCTAssertEqual(platform.cancelCalls, 0)
        platform.resumeSchedule()
        let createReceipt = await createTask.value
        for (index, task) in cancels.enumerated() {
            let receipt = await task.value
            XCTAssertEqual(receipt.requestID, ["cancel-one", "cancel-two"][index])
            XCTAssertEqual(receipt.state, .cancelled)
        }
        XCTAssertEqual(Set(completions), ["cancel-one", "cancel-two"])
        XCTAssertEqual(completions.count, 2)
        XCTAssertEqual(platform.cancelWriteCalls, 1)
        XCTAssertEqual(createReceipt.state, .cancelled)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .closedRemoved
        )
    }

    // F1: a local cleanup trigger must join an outstanding create, not prove
    // absence before that create can land. Prior tests released create first.
    @MainActor
    func testInFlightCreateOwnsLateCompletionAcrossDetachAndCleanup() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let request = makeRequest()
        let platform = SystemSchedulePlatformSpy()
        let entered = expectation(description: "create suspended")
        platform.suspendScheduleAfterWrite = true
        platform.onScheduleSuspended = { entered.fulfill() }
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        let create = Task { @MainActor in
            await coordinator.schedule(
                request, context: context,
                creationFence: { store.isActive(owner: owner) ? nil : .staleContext },
                postWriteFence: { store.isActive(owner: owner) ? nil : .staleContext }
            )
        }
        await fulfillment(of: [entered], timeout: 3)
        XCTAssertTrue(coordinator.detachActiveOwner())
        let cleanupEntered = expectation(description: "cleanup admitted")
        let cleanup = Task { @MainActor in
            cleanupEntered.fulfill()
            await coordinator.retryPendingCleanup()
        }
        await fulfillment(of: [cleanupEntered], timeout: 3)
        XCTAssertEqual(platform.cancelCalls, 0, "absence cannot settle while create can land")
        XCTAssertEqual(store.record(
            operationID: request.operationID, instanceID: request.instanceID, owner: owner
        )?.lifecycle, .detachedCleanupPending)
        platform.resumeSchedule()
        let receipt = await create.value
        await cleanup.value
        XCTAssertEqual(receipt.state, .staleContext)
        XCTAssertEqual(platform.scheduleWriteCalls, 1)
        XCTAssertEqual(platform.cancelCalls, 1)
        XCTAssertTrue(platform.systemItems.isEmpty, "the original slot must remove late success")
        XCTAssertEqual(store.record(
            operationID: request.operationID, instanceID: request.instanceID, owner: owner
        )?.lifecycle, .detachedCleaned)
    }

    // F3: terminal persistence failure must survive the cleanup -> create
    // return path, rather than being reconstructed from the older pending row.
    @MainActor
    func testCleanupTerminalCommitFailureReachesCreateReceipt() async {
        let owner = SystemScheduleManagementOwner(accountID: "account-1", ownerEpoch: "epoch-f3")
        let store = SystemScheduleStoreSpy(activeOwner: owner, failOnSaveCalls: [4])
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        let request = makeRequest(requestID: "create-f3")
        let receipt = await coordinator.schedule(
            request, context: makeContext(owner: owner),
            creationFence: { nil }, postWriteFence: { .cancelled }
        )
        XCTAssertEqual(platform.cancelWriteCalls, 1)
        XCTAssertTrue(platform.systemItems.isEmpty)
        XCTAssertEqual(receipt.requestID, "create-f3")
        XCTAssertEqual(receipt.error?.code, "local_state_write_failed")
        XCTAssertEqual(receipt.systemIdentifier, platform.systemIdentifier(for: request, owner: owner))
        XCTAssertEqual(store.record(
            operationID: request.operationID, instanceID: request.instanceID, owner: owner
        )?.lifecycle, .managedCleanupPending)
    }

    // Matrix 1: recovery/retry joins an issued create; the OS lookup is not a
    // substitute for its completion. The old suite tested sequential replay.
    @MainActor
    func testConcurrentRetryJoinsIssuedCreateWithoutRecoveryLookup() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let platform = SystemSchedulePlatformSpy()
        platform.suspendScheduleAfterWrite = true
        let entered = expectation(description: "create issued")
        platform.onScheduleSuspended = { entered.fulfill() }
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        var completed: [String] = []
        let first = Task { @MainActor in
            let result = await coordinator.schedule(makeRequest(requestID: "first"), context: context,
                creationFence: { nil }, postWriteFence: { nil })
            completed.append(result.requestID)
            return result
        }
        await fulfillment(of: [entered], timeout: 3)
        let joined = expectation(description: "retry admitted")
        let retry = Task { @MainActor in
            joined.fulfill()
            let result = await coordinator.schedule(makeRequest(requestID: "retry"), context: context,
                creationFence: { nil }, postWriteFence: { nil })
            completed.append(result.requestID)
            return result
        }
        await fulfillment(of: [joined], timeout: 3)
        XCTAssertTrue(completed.isEmpty)
        XCTAssertEqual(platform.existenceCalls, 0)
        platform.resumeSchedule()
        let original = await first.value
        let replay = await retry.value
        XCTAssertEqual(original.state, .scheduled)
        XCTAssertEqual(replay.state, .scheduled)
        XCTAssertEqual(replay.requestID, "retry")
        XCTAssertEqual(platform.scheduleCalls, 1)
        XCTAssertEqual(completed.count, 2)
        XCTAssertEqual(Set(completed), ["first", "retry"])
    }

    // Matrix 4: a suspended remove has one owner even when both a second
    // cancel and foreground cleanup arrive. No generation may discard it.
    @MainActor
    func testRemoveCompletionIsSharedByCancelAndForegroundCleanup() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        _ = await coordinator.schedule(makeRequest(), context: context,
            creationFence: { nil }, postWriteFence: { nil })
        let entered = expectation(description: "remove issued")
        platform.suspendCancelAfterWrite = true
        platform.onCancelSuspended = { entered.fulfill() }
        var completed: [String] = []
        let first = Task { @MainActor in
            let result = await coordinator.cancel(makeCancelRequest(requestID: "first"),
                context: context, stillCurrent: { true })
            completed.append(result.requestID)
            return result
        }
        await fulfillment(of: [entered], timeout: 3)
        let joined = expectation(description: "two cleanup triggers admitted")
        joined.expectedFulfillmentCount = 2
        let second = Task { @MainActor in
            joined.fulfill()
            let result = await coordinator.cancel(makeCancelRequest(requestID: "second"),
                context: context, stillCurrent: { true })
            completed.append(result.requestID)
            return result
        }
        let foreground = Task { @MainActor in
            joined.fulfill()
            await coordinator.retryPendingCleanup()
        }
        await fulfillment(of: [joined], timeout: 3)
        XCTAssertEqual(platform.cancelCalls, 1)
        XCTAssertTrue(completed.isEmpty)
        platform.resumeCancel()
        let one = await first.value
        let two = await second.value
        await foreground.value
        XCTAssertEqual(one.state, .cancelled)
        XCTAssertEqual(two.state, .cancelled)
        XCTAssertEqual(Set(completed), ["first", "second"])
        XCTAssertEqual(completed.count, 2)
        XCTAssertEqual(platform.cancelCalls, 1)
        XCTAssertEqual(store.record(operationID: makeRequest().operationID,
            instanceID: context.instanceID, owner: owner)?.lifecycle, .closedRemoved)
    }

    // Matrix 6: revocation is a synchronous control event, not queued behind
    // permission. No OS write follows a late permission completion.
    @MainActor
    func testCancelRevokesBeforeSuspendedPermissionReturns() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let platform = SystemSchedulePlatformSpy()
        platform.suspendBeforeScheduleWrite = true
        let entered = expectation(description: "permission suspended")
        platform.onPermissionSuspended = { entered.fulfill() }
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        let create = Task { @MainActor in
            await coordinator.schedule(makeRequest(), context: context,
                creationFence: { nil }, postWriteFence: { nil })
        }
        await fulfillment(of: [entered], timeout: 3)
        let joined = expectation(description: "cancel admitted")
        let cancel = Task { @MainActor in
            joined.fulfill()
            return await coordinator.cancel(makeCancelRequest(), context: context, stillCurrent: { true })
        }
        await fulfillment(of: [joined], timeout: 3)
        platform.resumePermission()
        let created = await create.value
        let cancelled = await cancel.value
        XCTAssertEqual(created.state, .cancelled)
        XCTAssertEqual(cancelled.state, .cancelled)
        XCTAssertEqual(platform.scheduleWriteCalls, 0)
        XCTAssertEqual(platform.cancelWriteCalls, 0)
    }

    // Matrix 7: fail real file commits at the named intent boundaries. The
    // committed predecessor remains readable and no dependent write is issued.
    @MainActor
    func testRequiredIntentCommitFailurePreventsDependentOSWrites() async throws {
        for failAt in [2, 3] {
            let (directory, initial) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let owner = try XCTUnwrap(initial.managementOwner(accountID: "account-1"))
            var commits = 0
            let store = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"),
                fileIO: FaultingSystemScheduleFileIO(beforeRename: {
                    commits += 1
                    if commits == failAt { throw CocoaError(.fileWriteUnknown) }
                }))
            let platform = SystemSchedulePlatformSpy()
            let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
            let request = makeRequest()
            let result = await coordinator.schedule(request, context: makeContext(owner: owner),
                creationFence: { nil }, postWriteFence: { .cancelled })
            XCTAssertEqual(result.error?.code, "local_state_write_failed")
            XCTAssertEqual(result.requestID, request.requestID)
            XCTAssertEqual(result.systemIdentifier, platform.systemIdentifier(for: request, owner: owner))
            XCTAssertEqual(platform.scheduleWriteCalls, failAt == 2 ? 0 : 1)
            XCTAssertEqual(platform.cancelWriteCalls, 0)
            if failAt == 2 {
                XCTAssertFalse(coordinator.requiresRecovery(request, context: makeContext(owner: owner)),
                               "an unissued create still needs confirmation, not automatic recovery")
            }
            let reopened = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
            XCTAssertEqual(reopened.record(operationID: request.operationID, instanceID: request.instanceID,
                owner: owner)?.lifecycle, failAt == 2 ? .reserved : .creatingUnknown)
        }
    }

    // Matrix 8 + 9: one failed terminal commit reaches every affected waiter.
    // A new coordinator then reopens the actual file and cleans exact identity,
    // with no recreation and no invented durable success before recovery.
    @MainActor
    func testCleanupCommitFailureFansOutAndRestartRecoversDurablePending() async throws {
        let (directory, initial) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(initial.managementOwner(accountID: "account-1"))
        var failCommits = false
        let store = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"),
            fileIO: FaultingSystemScheduleFileIO(beforeRename: { if failCommits { throw CocoaError(.fileWriteUnknown) } }))
        let platform = SystemSchedulePlatformSpy()
        platform.respectSystemItems = true
        platform.suspendScheduleAfterWrite = true
        platform.suspendCancelAfterWrite = true
        let created = expectation(description: "create issued")
        let removed = expectation(description: "remove issued")
        platform.onScheduleSuspended = { created.fulfill() }
        platform.onCancelSuspended = { removed.fulfill() }
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        let context = makeContext(owner: owner)
        var completions: [String] = []
        let create = Task { @MainActor in
            let result = await coordinator.schedule(makeRequest(requestID: "create"), context: context,
                creationFence: { nil }, postWriteFence: { nil })
            completions.append(result.requestID)
            return result
        }
        await fulfillment(of: [created], timeout: 3)
        let joined = expectation(description: "retry and two cancels admitted")
        joined.expectedFulfillmentCount = 3
        let retry = Task { @MainActor in
            joined.fulfill()
            let result = await coordinator.schedule(makeRequest(requestID: "retry"), context: context,
                creationFence: { nil }, postWriteFence: { nil })
            completions.append(result.requestID)
            return result
        }
        let cancels = ["cancel-a", "cancel-b"].map { id in
            Task { @MainActor in
                joined.fulfill()
                let result = await coordinator.cancel(makeCancelRequest(requestID: id),
                    context: context, stillCurrent: { true })
                completions.append(result.requestID)
                return result
            }
        }
        await fulfillment(of: [joined], timeout: 3)
        XCTAssertTrue(completions.isEmpty)
        platform.resumeSchedule()
        await fulfillment(of: [removed], timeout: 3)
        XCTAssertTrue(platform.systemItems.isEmpty)
        failCommits = true
        platform.resumeCancel()
        let receipts = [await create.value, await retry.value, await cancels[0].value, await cancels[1].value]
        for (index, receipt) in receipts.enumerated() {
            XCTAssertEqual(receipt.requestID, ["create", "retry", "cancel-a", "cancel-b"][index])
            XCTAssertEqual(receipt.error?.code, "local_state_write_failed")
            XCTAssertEqual(receipt.systemIdentifier, platform.systemIdentifier(for: makeRequest(), owner: owner))
        }
        XCTAssertEqual(Set(completions), ["create", "retry", "cancel-a", "cancel-b"])
        XCTAssertEqual(completions.count, 4)
        XCTAssertEqual(platform.scheduleCalls, 1)
        XCTAssertEqual(platform.cancelCalls, 1)
        let reopened = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
        XCTAssertEqual(reopened.record(operationID: makeRequest().operationID,
            instanceID: context.instanceID, owner: owner)?.lifecycle, .managedCleanupPending)
        failCommits = false
        let restartedStore = FileSystemSystemScheduleStore(fileURL: directory.appendingPathComponent("ledger.json"))
        let restarted = SystemScheduleCoordinator(platform: platform, store: restartedStore)
        await restarted.retryPendingCleanup()
        XCTAssertEqual(platform.scheduleCalls, 1)
        XCTAssertEqual(platform.cancelCalls, 2)
        XCTAssertEqual(platform.cancelWriteCalls, 1, "restart sees conclusive absence")
        XCTAssertEqual(Set(platform.cancelSystemIdentifiers), [platform.systemIdentifier(for: makeRequest(), owner: owner)])
        XCTAssertEqual(restartedStore.record(operationID: makeRequest().operationID,
            instanceID: context.instanceID, owner: owner)?.lifecycle, .closedRemoved)
    }

    // A rename may be visible even when directory fsync reports failure. A
    // retry must re-establish durability, not accept that visible terminal row.
    @MainActor
    func testVisibleButFailedTerminalCommitMustBeRecommittedBeforeReplay() async {
        for cancelling in [false, true] {
            let owner = SystemScheduleManagementOwner(accountID: "account-1", ownerEpoch: "visible-failure")
            let store = SystemScheduleStoreSpy(activeOwner: owner)
            let platform = SystemSchedulePlatformSpy()
            let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
            let context = makeContext(owner: owner)
            store.failAfterSaveCalls = cancelling ? [5] : [3]
            store.failOnSaveCalls = cancelling ? [6] : [4]
            let create = await coordinator.schedule(makeRequest(), context: context,
                creationFence: { nil }, postWriteFence: { nil })
            let first: SystemScheduleReceipt
            let retry: SystemScheduleReceipt
            if cancelling {
                XCTAssertEqual(create.state, .scheduled)
                first = await coordinator.cancel(makeCancelRequest(requestID: "first"), context: context,
                    stillCurrent: { true })
                retry = await coordinator.cancel(makeCancelRequest(requestID: "retry"), context: context,
                    stillCurrent: { true })
            } else {
                first = create
                retry = await coordinator.schedule(makeRequest(requestID: "retry"), context: context,
                    creationFence: { nil }, postWriteFence: { nil })
            }
            XCTAssertEqual(first.error?.code, "local_state_write_failed")
            XCTAssertEqual(retry.error?.code, "local_state_write_failed")
            XCTAssertEqual(retry.requestID, "retry")
            XCTAssertNotNil(retry.systemIdentifier)
            XCTAssertEqual(platform.scheduleWriteCalls, 1)
            XCTAssertEqual(platform.cancelWriteCalls, cancelling ? 1 : 0)
        }
    }

    @MainActor
    func testAcceptedItemRecommitsKnownFinalCandidateWithoutDuplicateCreate() async {
        let owner = SystemScheduleManagementOwner(
            accountID: "account-1",
            ownerEpoch: "owner-epoch-1"
        )
        let store = SystemScheduleStoreSpy(
            activeOwner: owner,
            failOnSaveCalls: [3]
        )
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        let request = makeRequest()
        let context = makeContext(owner: owner)

        let interrupted = await coordinator.schedule(
            request,
            context: context,
            creationFence: { nil },
            postWriteFence: { nil }
        )
        XCTAssertEqual(interrupted.state, .failed)
        XCTAssertEqual(interrupted.error?.code, "local_state_write_failed")
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .creatingUnknown
        )
        XCTAssertEqual(platform.scheduleWriteCalls, 1)

        store.failOnSaveCalls = []
        platform.existenceResults = [.exists(.authorized)]
        let recovered = await coordinator.schedule(
            makeRequest(requestID: "request-recovered"),
            context: context,
            creationFence: { nil },
            postWriteFence: { nil }
        )
        XCTAssertEqual(recovered.state, .scheduled)
        XCTAssertEqual(platform.existenceCalls, 0)
        XCTAssertEqual(platform.scheduleWriteCalls, 1)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .managedScheduled
        )
    }

    @MainActor
    func testUnknownRecoveryKeepsCreatingUnknownAndItsIdentity() async {
        let owner = SystemScheduleManagementOwner(
            accountID: "account-1",
            ownerEpoch: "owner-epoch-1"
        )
        let store = SystemScheduleStoreSpy(
            activeOwner: owner,
            failOnSaveCalls: [3]
        )
        let platform = SystemSchedulePlatformSpy()
        var coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        let request = makeRequest()
        let context = makeContext(owner: owner)

        _ = await coordinator.schedule(
            request,
            context: context,
            creationFence: { nil },
            postWriteFence: { nil }
        )
        let identifier = store.record(
            operationID: request.operationID,
            instanceID: request.instanceID,
            owner: owner
        )?.systemIdentifier

        store.failOnSaveCalls = []
        store.simulateProcessRestartBeforeRename()
        coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        platform.existenceResults = [
            .unknown(
                .failed(
                    code: "lookup_unknown",
                    message: "The item could not be inspected.",
                    systemIdentifier: identifier,
                    effectMayExist: true
                )
            ),
        ]
        let receipt = await coordinator.schedule(
            makeRequest(requestID: "request-recovery"),
            context: context,
            creationFence: { nil },
            postWriteFence: { nil }
        )

        XCTAssertEqual(receipt.state, .failed)
        XCTAssertEqual(receipt.error?.code, "lookup_unknown")
        XCTAssertEqual(receipt.systemIdentifier, identifier)
        XCTAssertEqual(platform.scheduleWriteCalls, 1)
        let record = store.record(
            operationID: request.operationID,
            instanceID: request.instanceID,
            owner: owner
        )
        XCTAssertEqual(record?.lifecycle, .creatingUnknown)
        XCTAssertEqual(record?.systemIdentifier, identifier)
        XCTAssertTrue(record?.effectMayExist == true)
    }

    // I3 review C3: recovery runs before request-expiry guards for every existence result.
    @MainActor
    func testExpiredCreatingUnknownRecoveryHandlesEveryExistenceResult() async {
        let cases: [(
            label: String,
            existence: SystemScheduleExistence,
            state: SystemScheduleState,
            lifecycle: StoredSystemSchedule.Lifecycle,
            cancelWrites: Int
        )] = [
            (
                "exists",
                .exists(.authorized),
                .expired,
                .closedRemoved,
                1
            ),
            (
                "absent",
                .absentConclusive(.authorized),
                .failed,
                .closedNoItem,
                0
            ),
            (
                "unknown",
                .unknown(
                    .failed(
                        code: "lookup_unknown",
                        message: "The item could not be inspected.",
                        effectMayExist: true
                    )
                ),
                .failed,
                .creatingUnknown,
                0
            ),
        ]

        for item in cases {
            let owner = SystemScheduleManagementOwner(
                accountID: "account-1",
                ownerEpoch: "owner-epoch-\(item.label)"
            )
            let store = SystemScheduleStoreSpy(
                activeOwner: owner,
                failOnSaveCalls: [3]
            )
            let platform = SystemSchedulePlatformSpy()
            var coordinator = SystemScheduleCoordinator(
                platform: platform,
                store: store
            )
            let request = makeRequest()
            let context = makeContext(owner: owner)
            _ = await coordinator.schedule(
                request,
                context: context,
                creationFence: { nil },
                postWriteFence: { nil }
            )
            let identifier = store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.systemIdentifier
            store.failOnSaveCalls = []
            store.simulateProcessRestartBeforeRename()
            coordinator = SystemScheduleCoordinator(platform: platform, store: store)
            platform.existenceResults = [item.existence]

            let receipt = await coordinator.schedule(
                makeRequest(requestID: "request-recovery-\(item.label)"),
                context: context,
                creationFence: { .expired },
                postWriteFence: { .expired }
            )

            XCTAssertEqual(receipt.state, item.state, item.label)
            XCTAssertEqual(platform.existenceCalls, 1, item.label)
            XCTAssertEqual(platform.scheduleWriteCalls, 1, item.label)
            XCTAssertEqual(platform.cancelWriteCalls, item.cancelWrites, item.label)
            let record = store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )
            XCTAssertEqual(record?.lifecycle, item.lifecycle, item.label)
            if item.label == "unknown" {
                XCTAssertEqual(receipt.systemIdentifier, identifier)
                XCTAssertEqual(record?.systemIdentifier, identifier)
            }
        }
    }

    // I3 review E6: conclusive absence is a terminal no-item tombstone, never a recreate.
    @MainActor
    func testConclusiveAbsenceClosesRecoveryWithoutAnotherCreate() async {
        let owner = SystemScheduleManagementOwner(
            accountID: "account-1",
            ownerEpoch: "owner-epoch-absence"
        )
        let store = SystemScheduleStoreSpy(activeOwner: owner)
        let request = makeRequest()
        let platform = SystemSchedulePlatformSpy()
        XCTAssertTrue(
            store.save(
                StoredSystemSchedule(
                    operationID: request.operationID,
                    owner: owner,
                    intent: StoredSystemScheduleIntent(request: request),
                    systemIdentifier: platform.systemIdentifier(for: request, owner: owner),
                    authorization: .authorized,
                    lifecycle: .creatingUnknown,
                    effectMayExist: true,
                    generation: 2,
                    createState: nil,
                    lastError: nil,
                    updatedAt: now
                )
            )
        )
        platform.existenceResults = [.absentConclusive(.authorized)]
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        let receipt = await coordinator.schedule(
            makeRequest(requestID: "request-recovery-absent"),
            context: makeContext(owner: owner),
            creationFence: { nil },
            postWriteFence: { nil }
        )

        XCTAssertEqual(receipt.state, .failed)
        XCTAssertEqual(receipt.error?.code, "recovery_item_absent")
        XCTAssertEqual(platform.existenceCalls, 1)
        XCTAssertEqual(platform.scheduleWriteCalls, 0)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .closedNoItem
        )
    }

    @MainActor
    func testContextChangeAfterCancelLookupPreventsSystemRemoval() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let request = makeRequest()
        let platform = SystemSchedulePlatformSpy()
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        _ = await coordinator.schedule(
            request,
            context: context,
            creationFence: { nil },
            postWriteFence: { nil }
        )
        var current = true
        platform.onBeforeCancelWrite = { current = false }
        let receipt = await coordinator.cancel(
            makeCancelRequest(),
            context: context,
            stillCurrent: { current }
        )

        XCTAssertEqual(receipt.state, .staleContext)
        XCTAssertEqual(platform.cancelCalls, 1)
        XCTAssertEqual(platform.cancelWriteCalls, 0)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .managedCleanupPending
        )
    }

    @MainActor
    func testCleanupFailureRetainsIdentityAndLifecycleRetryRemovesIt() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let request = makeRequest()
        let platform = SystemSchedulePlatformSpy()
        platform.scheduleResult = .failure(
            .failed(
                code: "schedule_unknown",
                message: "Creation may have succeeded.",
                systemIdentifier: platform.systemIdentifier(for: request, owner: owner),
                effectMayExist: true
            )
        )
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        let failed = await coordinator.schedule(
            request,
            context: context,
            creationFence: { nil },
            postWriteFence: { nil }
        )
        XCTAssertEqual(failed.state, .failed)
        XCTAssertNotNil(failed.systemIdentifier)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .managedCleanupPending
        )

        platform.cancelResult = .failure(
            .failed(
                code: "cleanup_failed",
                message: "Cleanup failed.",
                systemIdentifier: failed.systemIdentifier,
                effectMayExist: true
            )
        )
        await coordinator.retryPendingCleanup()
        XCTAssertEqual(platform.cancelSystemIdentifiers.last, failed.systemIdentifier)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .managedCleanupPending
        )

        platform.cancelResult = .success(.authorized)
        await coordinator.retryPendingCleanup()
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .closedRemoved
        )
    }

    @MainActor
    func testLifecycleCleanupPrefersPendingRecordOverNewerTombstone() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let request = makeRequest()
        let firstOwner = try XCTUnwrap(
            store.managementOwner(accountID: "account-1")
        )
        let platform = SystemSchedulePlatformSpy()
        let pendingIdentifier = platform.systemIdentifier(
            for: request,
            owner: firstOwner
        )
        XCTAssertTrue(
            store.save(
                cleanupPendingRecord(
                    request: request,
                    owner: firstOwner,
                    systemIdentifier: pendingIdentifier,
                    updatedAt: now
                )
            )
        )
        let currentOwner = try XCTUnwrap(
            store.managementOwner(accountID: "account-2")
        )
        var tombstone = cleanupPendingRecord(
            request: request,
            owner: currentOwner,
            systemIdentifier: platform.systemIdentifier(
                for: request,
                owner: currentOwner
            ),
            updatedAt: now.addingTimeInterval(1)
        )
        tombstone.lifecycle = .closedRemoved
        tombstone.effectMayExist = false
        XCTAssertTrue(store.save(tombstone))
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        await coordinator.retryPendingCleanup()

        XCTAssertEqual(platform.cancelSystemIdentifiers, [pendingIdentifier])
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: firstOwner
            )?.lifecycle,
            .detachedCleaned
        )
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: currentOwner
            )?.lifecycle,
            .closedRemoved
        )
    }

    // I3 review D6: terminal platform evidence persists the observed authorization atomically.
    @MainActor
    func testTerminalPlatformFailurePersistsObservedAuthorization() async throws {
        let cases: [(
            failure: SystemSchedulePlatformFailure,
            state: SystemScheduleState,
            authorization: SystemScheduleAuthorization
        )] = [
            (.permissionDenied(.denied), .permissionDenied, .denied),
            (.unsupported, .unsupported, .unsupported),
        ]
        for testCase in cases {
            let (directory, store) = try makeStore()
            defer { try? FileManager.default.removeItem(at: directory) }
            let owner = try XCTUnwrap(
                store.managementOwner(accountID: "account-1")
            )
            let context = makeContext(owner: owner)
            let request = makeRequest()
            let platform = SystemSchedulePlatformSpy()
            platform.alarmAuthorization = .notDetermined
            platform.scheduleResult = .failure(testCase.failure)
            let coordinator = SystemScheduleCoordinator(
                platform: platform,
                store: store
            )

            let receipt = await coordinator.schedule(
                request,
                context: context,
                creationFence: { nil },
                postWriteFence: { nil }
            )

            XCTAssertEqual(receipt.state, testCase.state)
            XCTAssertEqual(receipt.authorization, testCase.authorization)
            let record = try XCTUnwrap(
                store.record(
                    operationID: request.operationID,
                    instanceID: request.instanceID,
                    owner: owner
                )
            )
            XCTAssertEqual(record.authorization, testCase.authorization)
            XCTAssertEqual(record.lifecycle, .closedNoItem)
        }
    }

    // I3 review D3: a lookup returning after logout keeps exact detached cleanup identity.
    @MainActor
    func testLogoutDuringRecoveryLookupPreservesIdentityForLocalCleanup() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let request = makeRequest()
        let platform = SystemSchedulePlatformSpy()
        let identifier = platform.systemIdentifier(for: request, owner: owner)
        XCTAssertTrue(
            store.save(
                StoredSystemSchedule(
                    operationID: request.operationID,
                    owner: owner,
                    intent: StoredSystemScheduleIntent(request: request),
                    systemIdentifier: identifier,
                    authorization: .authorized,
                    lifecycle: .creatingUnknown,
                    effectMayExist: true,
                    generation: 2,
                    createState: nil,
                    lastError: nil,
                    updatedAt: now
                )
            )
        )
        platform.existenceResults = [.exists(.authorized)]
        platform.suspendExistence = true
        platform.cancelResult = .failure(
            .failed(
                code: "cleanup_failed",
                message: "Cleanup failed.",
                systemIdentifier: identifier,
                effectMayExist: true
            )
        )
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        let recovery = Task { @MainActor in
            await coordinator.schedule(
                request,
                context: context,
                creationFence: {
                    store.isActive(owner: owner) ? nil : .staleContext
                },
                postWriteFence: {
                    store.isActive(owner: owner) ? nil : .staleContext
                }
            )
        }
        await eventually { platform.hasSuspendedExistence }
        coordinator.detachActiveOwner()
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .detachedCleanupPending
        )
        platform.resumeExistence()

        let receipt = await recovery.value
        XCTAssertEqual(receipt.state, .staleContext)
        XCTAssertEqual(receipt.systemIdentifier, identifier)
        XCTAssertEqual(platform.cancelSystemIdentifiers, [identifier])
        XCTAssertEqual(platform.cancelWriteCalls, 1)
        let retained = try XCTUnwrap(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )
        )
        XCTAssertEqual(retained.lifecycle, .detachedCleanupPending)
        XCTAssertEqual(retained.systemIdentifier, identifier)
        XCTAssertTrue(retained.effectMayExist)
        XCTAssertEqual(retained.lastError?.code, "cleanup_failed")
    }

    @MainActor
    func testDeadlineCrossedBeforePlatformWriteCreatesNoSystemItem() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let request = makeRequest(expiresAt: now.addingTimeInterval(10))
        var currentTime = now
        let platform = SystemSchedulePlatformSpy()
        platform.onBeforeScheduleWrite = {
            currentTime = self.now.addingTimeInterval(20)
        }
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)
        let creationFence = {
            currentTime >= request.expiresAt
                ? SystemScheduleFenceFailure.expired
                : nil
        }

        let receipt = await coordinator.schedule(
            request,
            context: context,
            creationFence: creationFence,
            postWriteFence: { nil }
        )

        XCTAssertEqual(receipt.state, .expired)
        XCTAssertEqual(platform.scheduleCalls, 1)
        XCTAssertEqual(platform.scheduleWriteCalls, 0)
        XCTAssertEqual(platform.cancelWriteCalls, 0)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .closedNoItem
        )
    }

    @MainActor
    func testDeadlineCrossedAfterPlatformWriteKeepsScheduledResultWithoutCleanup() async throws {
        let (directory, store) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        let context = makeContext(owner: owner)
        let request = makeRequest(expiresAt: now.addingTimeInterval(10))
        var currentTime = now
        let platform = SystemSchedulePlatformSpy()
        platform.onScheduleWrite = {
            currentTime = self.now.addingTimeInterval(20)
        }
        let coordinator = SystemScheduleCoordinator(platform: platform, store: store)

        let receipt = await coordinator.schedule(
            request,
            context: context,
            creationFence: {
                currentTime >= request.expiresAt ? .expired : nil
            },
            postWriteFence: { nil }
        )

        XCTAssertEqual(receipt.state, .scheduled)
        XCTAssertEqual(platform.scheduleWriteCalls, 1)
        XCTAssertEqual(platform.cancelWriteCalls, 0)
        XCTAssertEqual(
            store.record(
                operationID: request.operationID,
                instanceID: request.instanceID,
                owner: owner
            )?.lifecycle,
            .managedScheduled
        )
    }

    @MainActor
    func testPlatformIdentityIncludesOwnerEpochAndInstance() throws {
        let platform = LiveSystemSchedulePlatform()
        let request = makeRequest()
        let owner = SystemScheduleManagementOwner(
            accountID: "account-1",
            ownerEpoch: "owner-epoch-1"
        )
        let otherOwner = SystemScheduleManagementOwner(
            accountID: "account-1",
            ownerEpoch: "owner-epoch-2"
        )

        XCTAssertEqual(
            platform.systemIdentifier(for: request, owner: owner),
            platform.systemIdentifier(
                for: makeRequest(requestID: "retry"),
                owner: owner
            )
        )
        XCTAssertNotEqual(
            platform.systemIdentifier(for: request, owner: owner),
            platform.systemIdentifier(for: request, owner: otherOwner)
        )
        XCTAssertNotEqual(
            platform.systemIdentifier(for: request, owner: owner),
            platform.systemIdentifier(
                for: makeRequest(instanceID: "instance-2"),
                owner: owner
            )
        )
    }

    @MainActor
    func testReminderDatesHaveAStartMatchingTheDueDate() throws {
        let reminderRequest = SystemScheduleRequest(
            requestID: "reminder-request",
            operationID: "reminder-operation",
            kind: .reminder,
            title: "Take medicine",
            fireAt: now.addingTimeInterval(3_600),
            timeZoneIdentifier: "Asia/Shanghai",
            instanceID: "instance-1",
            sessionID: "session-1",
            expiresAt: now.addingTimeInterval(300)
        )
        let reminder = EKReminder(eventStore: EKEventStore())
        let timeZone = try XCTUnwrap(TimeZone(identifier: "Asia/Shanghai"))
        LiveSystemSchedulePlatform.configureReminderDates(
            reminder,
            request: reminderRequest,
            timeZone: timeZone
        )
        let start = try XCTUnwrap(reminder.startDateComponents)
        let due = try XCTUnwrap(reminder.dueDateComponents)
        for component in [
            Calendar.Component.year,
            .month,
            .day,
            .hour,
            .minute,
            .second,
        ] {
            XCTAssertEqual(
                start.value(for: component),
                due.value(for: component),
                "Mismatched \(component)"
            )
        }
        XCTAssertEqual(start.timeZone, due.timeZone)
    }

    @MainActor
    func testAccessibilityAnnouncerMovesFocusAndReportsBothScreenChanges() {
        var focused = false
        var notifications: [UIAccessibility.Notification] = []
        let announcer = SystemScheduleAccessibilityAnnouncer {
            notifications.append($0)
        }

        announcer.didPresent { focused = true }
        announcer.didDismiss()

        XCTAssertTrue(focused)
        XCTAssertEqual(notifications, [.screenChanged, .screenChanged])
    }

    func testHeroDisplayHidesSameTimeZoneAndBadgesCrossTimeZone() throws {
        let now = try parseVectorDate("2026-12-07T04:00:00.000Z")
        let fireAt = try parseVectorDate("2026-12-07T04:40:00.000Z")
        let shanghai = try XCTUnwrap(TimeZone(identifier: "Asia/Shanghai"))

        let sameZone = SystemScheduleHeroDisplay.make(
            fireAt: fireAt,
            timeZoneIdentifier: "Asia/Shanghai",
            now: now,
            deviceTimeZone: shanghai,
            locale: Locale(identifier: "en_US")
        )
        XCTAssertEqual(sameZone.timeText, "12:40")
        XCTAssertTrue(sameZone.dateText.hasPrefix("Today · "), sameZone.dateText)
        XCTAssertNil(sameZone.crossTimeZoneBadge)

        let sameZoneZh = SystemScheduleHeroDisplay.make(
            fireAt: fireAt,
            timeZoneIdentifier: "Asia/Shanghai",
            now: now,
            deviceTimeZone: shanghai,
            locale: Locale(identifier: "zh_Hans")
        )
        XCTAssertTrue(sameZoneZh.dateText.hasPrefix("今天 · "), sameZoneZh.dateText)

        let crossZone = SystemScheduleHeroDisplay.make(
            fireAt: fireAt,
            timeZoneIdentifier: "America/New_York",
            now: now,
            deviceTimeZone: shanghai,
            locale: Locale(identifier: "en_US")
        )
        XCTAssertEqual(crossZone.timeText, "23:40")
        XCTAssertNotNil(crossZone.crossTimeZoneBadge)
        XCTAssertTrue(crossZone.crossTimeZoneBadge?.contains("UTC-5") == true)
    }

    func testDeferredScheduleReceiptDoesNotSettleClaim() {
        let deferred: [String: Any] = [
            "state": SystemScheduleState.staleContext.rawValue,
            "error": ["code": "deferred", "message": "Deferred by user."],
        ]
        XCTAssertFalse(SystemScheduleClaim.settles(deferred))

        let request = SystemScheduleRequest(
            requestID: "dreq_0123456789abcdef0123456789abcdef",
            operationID: "op_1",
            kind: .alarm,
            title: "Morning",
            fireAt: Date(timeIntervalSince1970: 1_900_000_000),
            timeZoneIdentifier: "Asia/Shanghai",
            instanceID: "inst_1",
            sessionID: "ses_1",
            expiresAt: Date(timeIntervalSince1970: 1_900_000_300)
        )
        let legacyConfirmation = SystemScheduleConfirmation(
            id: UUID(),
            request: request,
            instanceName: "alex",
            isSubmitting: false
        )
        XCTAssertFalse(legacyConfirmation.canDefer)
        let deviceChannelConfirmation = SystemScheduleConfirmation(
            id: UUID(),
            request: request,
            instanceName: "alex",
            isSubmitting: false,
            canDefer: true
        )
        XCTAssertTrue(deviceChannelConfirmation.canDefer)
    }

    /// The confirmation sheet must hug its content height at default text size
    /// (grabber at the top edge, no empty white bands above/below) and cap its
    /// height with vertical scrolling at the largest accessibility text size.
    @MainActor
    func testConfirmationSheetSizesToContentAndScrollsAtLargestAccessibilitySize() async throws {
        let scene = try XCTUnwrap(
            UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first
        )
        let previous = scene.windows.first(where: \.isKeyWindow)
        let viewport = CGSize(width: 402, height: 874)
        let window = UIWindow(windowScene: scene)
        window.frame = scene.coordinateSpace.bounds
        window.overrideUserInterfaceStyle = .light
        window.makeKeyAndVisible()
        defer {
            window.isHidden = true
            window.rootViewController = nil
            previous?.makeKeyAndVisible()
        }

        let now = try parseVectorDate("2026-12-12T08:00:00.000Z")
        let fireAt = try parseVectorDate("2026-12-12T08:25:00.000Z")

        struct SheetMeasurement {
            let surfaceTopY: Int
            let firstContentY: Int
            let lastContentY: Int
            let safeTopY: Int
            let safeBottomY: Int
            let bottomSafePixelWhite: Bool
            let backdropPixelDimmedBlue: Bool
            let scrollableViews: [(contentHeight: CGFloat, boundsHeight: CGFloat)]
        }

        func collectScrollViews(in view: UIView) -> [UIScrollView] {
            var result: [UIScrollView] = []
            if let scroll = view as? UIScrollView { result.append(scroll) }
            for subview in view.subviews {
                result.append(contentsOf: collectScrollViews(in: subview))
            }
            return result
        }

        func measure(
            kind: SystemScheduleKind,
            title: String,
            timeZoneIdentifier: String = "Asia/Shanghai",
            canDefer: Bool = true,
            dynamicTypeSize: DynamicTypeSize
        ) async throws -> SheetMeasurement {
            let request = SystemScheduleRequest(
                requestID: "dreq_0123456789abcdef0123456789abcdef",
                operationID: "op_layout_test",
                kind: kind,
                title: title,
                fireAt: fireAt,
                timeZoneIdentifier: timeZoneIdentifier,
                instanceID: "inst_1",
                sessionID: "ses_1",
                expiresAt: now.addingTimeInterval(300)
            )
            let confirmation = SystemScheduleConfirmation(
                id: UUID(),
                request: request,
                instanceName: "alex",
                isSubmitting: false,
                canDefer: canDefer
            )
            let root = ZStack {
                Color(red: 0, green: 0, blue: 1).ignoresSafeArea()
                SystemScheduleConfirmationOverlay(
                    confirmation: confirmation,
                    now: now,
                    confirm: {},
                    cancel: {},
                    deferConfirmation: {}
                )
            }
            .environment(\.dynamicTypeSize, dynamicTypeSize)
            .environment(\.locale, Locale(identifier: "zh_Hans"))

            let container = UIViewController()
            let host = UIHostingController(rootView: root)
            container.addChild(host)
            container.view.addSubview(host.view)
            host.view.translatesAutoresizingMaskIntoConstraints = true
            host.view.autoresizingMask = []
            host.view.frame = CGRect(origin: .zero, size: viewport)
            host.didMove(toParent: container)
            window.rootViewController = container
            container.view.layoutIfNeeded()

            // Ensure iPhone 17 Pro safe-area insets (top >= 62, bottom >= 34)
            // even if another simulator model runs the suite.
            let currentInsets = host.view.safeAreaInsets
            host.additionalSafeAreaInsets = UIEdgeInsets(
                top: max(0, 62 - currentInsets.top),
                left: 0,
                bottom: max(0, 34 - currentInsets.bottom),
                right: 0
            )
            host.view.setNeedsLayout()
            host.view.layoutIfNeeded()
            try await Task.sleep(for: .milliseconds(250))
            host.view.layoutIfNeeded()

            let width = Int(viewport.width)
            let height = Int(viewport.height)
            let format = UIGraphicsImageRendererFormat()
            format.scale = 1
            format.opaque = true
            let image = UIGraphicsImageRenderer(bounds: host.view.bounds, format: format).image { _ in
                XCTAssertTrue(host.view.drawHierarchy(in: host.view.bounds, afterScreenUpdates: true))
            }
            let cgImage = try XCTUnwrap(image.cgImage)
            var pixels = [UInt8](repeating: 0, count: width * height * 4)
            let colorSpace = CGColorSpaceCreateDeviceRGB()
            let context = try XCTUnwrap(CGContext(
                data: &pixels,
                width: width,
                height: height,
                bitsPerComponent: 8,
                bytesPerRow: width * 4,
                space: colorSpace,
                bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
            ))
            context.draw(cgImage, in: CGRect(x: 0, y: 0, width: width, height: height))

            func rgb(_ x: Int, _ y: Int) -> (r: UInt8, g: UInt8, b: UInt8) {
                let offset = (y * width + x) * 4
                return (pixels[offset], pixels[offset + 1], pixels[offset + 2])
            }
            func isSheetWhite(_ c: (r: UInt8, g: UInt8, b: UInt8)) -> Bool {
                c.r >= 246 && c.g >= 246 && c.b >= 246
            }

            let safeTopY = Int(host.view.safeAreaInsets.top.rounded())
            let safeBottomY = height - Int(host.view.safeAreaInsets.bottom.rounded())
            let centerX = width / 2

            let surfaceTopY = try XCTUnwrap(
                (0..<safeBottomY).first { isSheetWhite(rgb(centerX, $0)) },
                "Expected white confirmation sheet surface in rendered frame"
            )

            // Scan strictly inside the 28 pt top corner radius so rounded corners
            // never register as sheet content.
            var firstContentY: Int?
            var lastContentY: Int?
            for y in surfaceTopY..<safeBottomY {
                var rowHasContent = false
                for x in 32..<(width - 32) {
                    let c = rgb(x, y)
                    if min(c.r, min(c.g, c.b)) < 238 {
                        rowHasContent = true
                        break
                    }
                }
                if rowHasContent {
                    if firstContentY == nil { firstContentY = y }
                    lastContentY = y
                }
            }

            let bottomPixel = rgb(centerX, height - 4)
            let backdropY = max(1, surfaceTopY - 60)
            let backdropPixel = rgb(centerX, backdropY)
            let scrollViews = collectScrollViews(in: host.view).map {
                (contentHeight: $0.contentSize.height, boundsHeight: $0.bounds.height)
            }

            return SheetMeasurement(
                surfaceTopY: surfaceTopY,
                firstContentY: try XCTUnwrap(firstContentY, "Expected visible content inside sheet"),
                lastContentY: try XCTUnwrap(lastContentY, "Expected visible content inside sheet"),
                safeTopY: safeTopY,
                safeBottomY: safeBottomY,
                bottomSafePixelWhite: isSheetWhite(bottomPixel),
                backdropPixelDimmedBlue: backdropPixel.r < 30 && backdropPixel.b > 100,
                scrollableViews: scrollViews
            )
        }

        // Default text size (alarm & reminder, deferrable and non-deferrable):
        // sheet must hug its content rather than expanding to max height.
        for kind in SystemScheduleKind.allCases {
            for canDefer in [true, false] {
                let m = try await measure(
                    kind: kind,
                    title: "Avibe 闹钟测试",
                    canDefer: canDefer,
                    dynamicTypeSize: .large
                )
                let surfaceSafeHeight = m.safeBottomY - m.surfaceTopY
                let contentHeight = m.lastContentY - m.firstContentY
                let topBlankGap = m.firstContentY - m.surfaceTopY
                let bottomBlankGap = m.safeBottomY - m.lastContentY
                let maxSheetHeight = (m.safeBottomY - m.safeTopY) - 20

                XCTAssertLessThanOrEqual(
                    topBlankGap,
                    canDefer ? 24 : 44,
                    "\(kind) canDefer=\(canDefer): top content must sit at top edge of sheet (topBlankGap=\(topBlankGap))"
                )
                XCTAssertLessThanOrEqual(
                    bottomBlankGap,
                    32,
                    "\(kind) canDefer=\(canDefer): no blank band below action buttons (bottomBlankGap=\(bottomBlankGap))"
                )
                XCTAssertLessThanOrEqual(
                    surfaceSafeHeight - contentHeight,
                    canDefer ? 48 : 68,
                    "\(kind) canDefer=\(canDefer): surface height (\(surfaceSafeHeight)) must match content height (\(contentHeight)) plus paddings"
                )
                XCTAssertLessThan(
                    surfaceSafeHeight,
                    maxSheetHeight - 150,
                    "\(kind) canDefer=\(canDefer): default-size sheet must not expand to maxSheetHeight (\(maxSheetHeight)); got \(surfaceSafeHeight)"
                )
                XCTAssertTrue(
                    m.bottomSafePixelWhite,
                    "\(kind) canDefer=\(canDefer): sheet surface must extend under the bottom safe area"
                )
                XCTAssertTrue(
                    m.backdropPixelDimmedBlue,
                    "\(kind) canDefer=\(canDefer): dimmed backdrop must remain visible above the compact sheet"
                )
                XCTAssertTrue(
                    m.scrollableViews.allSatisfy { $0.contentHeight <= $0.boundsHeight + 1 },
                    "\(kind) canDefer=\(canDefer): default text size should not require scrolling"
                )
            }
        }

        // Largest accessibility size (AX5) with a 3-line title and cross-TZ badge:
        // sheet must cap at safe top + 20 pt and scroll vertically instead of overflowing.
        let ax5 = try await measure(
            kind: .alarm,
            title: "和纽约团队同步发布并核对跨时区值班交接清单与全部回滚预案，确保窗口内稳定运行",
            timeZoneIdentifier: "America/New_York",
            dynamicTypeSize: .accessibility5
        )
        XCTAssertGreaterThanOrEqual(
            ax5.surfaceTopY,
            ax5.safeTopY + 18,
            "AX5 sheet must stay below the 20 pt top margin (surfaceTopY=\(ax5.surfaceTopY), safeTopY=\(ax5.safeTopY))"
        )
        XCTAssertLessThanOrEqual(
            ax5.firstContentY - ax5.surfaceTopY,
            24,
            "AX5 grabber must stay at the top edge of the sheet"
        )
        XCTAssertTrue(
            ax5.scrollableViews.contains { $0.contentHeight > $0.boundsHeight + 1 },
            "AX5 overflowing content must scroll vertically (scrollViews=\(ax5.scrollableViews))"
        )
    }

    /// The schedule confirmation card must follow the Avibe page's resolved
    /// color scheme (light on iOS dark, dark on iOS light) rather than iOS's
    /// system appearance, and fall back to iOS only when no scheme is known.
    @MainActor
    func testConfirmationSheetFollowsAvibePageColorScheme() async throws {
        let scene = try XCTUnwrap(
            UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first
        )
        let previous = scene.windows.first(where: \.isKeyWindow)
        let viewport = CGSize(width: 402, height: 874)
        let window = UIWindow(windowScene: scene)
        window.frame = scene.coordinateSpace.bounds
        window.makeKeyAndVisible()
        defer {
            window.isHidden = true
            window.rootViewController = nil
            previous?.makeKeyAndVisible()
        }

        let now = try parseVectorDate("2026-12-12T08:00:00.000Z")
        let fireAt = try parseVectorDate("2026-12-12T08:25:00.000Z")
        let request = SystemScheduleRequest(
            requestID: "dreq_0123456789abcdef0123456789abcdef",
            operationID: "op_theme_test",
            kind: .alarm,
            title: "Avibe 闹钟测试",
            fireAt: fireAt,
            timeZoneIdentifier: "Asia/Shanghai",
            instanceID: "inst_theme",
            sessionID: "ses_1",
            expiresAt: now.addingTimeInterval(300)
        )
        let confirmation = SystemScheduleConfirmation(
            id: UUID(),
            request: request,
            instanceName: "alex",
            isSubmitting: false,
            canDefer: true
        )

        struct ThemeSample {
            let surface: (r: UInt8, g: UInt8, b: UInt8)
            let accent: (r: UInt8, g: UInt8, b: UInt8)?
        }

        func renderSample(
            iosStyle: UIUserInterfaceStyle,
            avibeScheme: PageColorScheme?
        ) async throws -> ThemeSample {
            window.overrideUserInterfaceStyle = iosStyle
            let root = ZStack {
                Color(red: 0, green: 0, blue: 1).ignoresSafeArea()
                SystemScheduleConfirmationOverlay(
                    confirmation: confirmation,
                    now: now,
                    pageColorScheme: avibeScheme,
                    confirm: {},
                    cancel: {},
                    deferConfirmation: {}
                )
            }
            .environment(\.locale, Locale(identifier: "zh_Hans"))

            let container = UIViewController()
            let host = UIHostingController(rootView: root)
            container.addChild(host)
            container.view.addSubview(host.view)
            host.view.translatesAutoresizingMaskIntoConstraints = true
            host.view.autoresizingMask = []
            host.view.frame = CGRect(origin: .zero, size: viewport)
            host.didMove(toParent: container)
            window.rootViewController = container
            container.view.layoutIfNeeded()

            let currentInsets = host.view.safeAreaInsets
            host.additionalSafeAreaInsets = UIEdgeInsets(
                top: max(0, 62 - currentInsets.top),
                left: 0,
                bottom: max(0, 34 - currentInsets.bottom),
                right: 0
            )
            host.view.setNeedsLayout()
            host.view.layoutIfNeeded()
            try await Task.sleep(for: .milliseconds(250))
            host.view.layoutIfNeeded()

            let width = Int(viewport.width)
            let height = Int(viewport.height)
            let format = UIGraphicsImageRendererFormat()
            format.scale = 1
            format.opaque = true
            let image = UIGraphicsImageRenderer(bounds: host.view.bounds, format: format).image { _ in
                XCTAssertTrue(host.view.drawHierarchy(in: host.view.bounds, afterScreenUpdates: true))
            }
            let cgImage = try XCTUnwrap(image.cgImage)
            var pixels = [UInt8](repeating: 0, count: width * height * 4)
            let context = try XCTUnwrap(CGContext(
                data: &pixels,
                width: width,
                height: height,
                bitsPerComponent: 8,
                bytesPerRow: width * 4,
                space: CGColorSpaceCreateDeviceRGB(),
                bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
            ))
            context.draw(cgImage, in: CGRect(x: 0, y: 0, width: width, height: height))

            func rgb(_ x: Int, _ y: Int) -> (r: UInt8, g: UInt8, b: UInt8) {
                let offset = (y * width + x) * 4
                return (pixels[offset], pixels[offset + 1], pixels[offset + 2])
            }

            // Bottom safe-area bleed is pure `Color(uiColor: .systemBackground)`.
            let surface = rgb(width / 2, height - 4)

            // Locate solid green pixels inside the confirm button (AvibeStyle.accent:
            // #10B981 light vs #5BFFA0 dark) in the lower half of the sheet.
            let safeBottomY = height - Int(host.view.safeAreaInsets.bottom.rounded())
            var accentSamples: [(r: UInt8, g: UInt8, b: UInt8)] = []
            for y in stride(from: height / 2, to: safeBottomY, by: 2) {
                for x in stride(from: width / 2, to: width - 24, by: 2) {
                    let p = rgb(x, y)
                    if Int(p.g) - Int(p.r) > 50, Int(p.g) - Int(p.b) > 25 {
                        accentSamples.append(p)
                    }
                }
            }
            let accent = accentSamples.isEmpty ? nil : accentSamples[accentSamples.count / 2]
            return ThemeSample(surface: surface, accent: accent)
        }

        // 1. Avibe light on iOS dark -> light surface & light mint accent (#10B981).
        let lightOnDark = try await renderSample(iosStyle: .dark, avibeScheme: .light)
        XCTAssertGreaterThanOrEqual(
            min(lightOnDark.surface.r, min(lightOnDark.surface.g, lightOnDark.surface.b)),
            240,
            "Avibe light on iOS dark must render a light sheet surface; got \(lightOnDark.surface)"
        )
        let lightAccent = try XCTUnwrap(lightOnDark.accent, "Expected confirm button accent fill")
        XCTAssertLessThan(
            lightAccent.r,
            50,
            "Avibe light on iOS dark must use light AccentColor (#10B981); got \(lightAccent)"
        )
        XCTAssertLessThan(
            lightAccent.g,
            220,
            "Avibe light on iOS dark must use light AccentColor (#10B981), not dark (#5BFFA0); got \(lightAccent)"
        )

        // 2. Avibe dark on iOS light -> dark surface & dark mint accent (#5BFFA0).
        let darkOnLight = try await renderSample(iosStyle: .light, avibeScheme: .dark)
        XCTAssertLessThanOrEqual(
            max(darkOnLight.surface.r, max(darkOnLight.surface.g, darkOnLight.surface.b)),
            25,
            "Avibe dark on iOS light must render a dark sheet surface; got \(darkOnLight.surface)"
        )
        let darkAccent = try XCTUnwrap(darkOnLight.accent, "Expected confirm button accent fill")
        XCTAssertGreaterThanOrEqual(
            darkAccent.g,
            230,
            "Avibe dark on iOS light must use dark AccentColor (#5BFFA0); got \(darkAccent)"
        )

        // 3. Unknown Avibe scheme (nil) follows iOS dark and iOS light.
        let nilOnDark = try await renderSample(iosStyle: .dark, avibeScheme: nil)
        XCTAssertLessThanOrEqual(
            max(nilOnDark.surface.r, max(nilOnDark.surface.g, nilOnDark.surface.b)),
            25,
            "Unknown Avibe scheme on iOS dark must follow iOS dark; got \(nilOnDark.surface)"
        )

        let nilOnLight = try await renderSample(iosStyle: .light, avibeScheme: nil)
        XCTAssertGreaterThanOrEqual(
            min(nilOnLight.surface.r, min(nilOnLight.surface.g, nilOnLight.surface.b)),
            240,
            "Unknown Avibe scheme on iOS light must follow iOS light; got \(nilOnLight.surface)"
        )
    }

    /// The remembered-scheme store persists only the closed `"light"`/`"dark"`
    /// alphabet per instance ID, ignores `nil` reports so resets never erase
    /// the last known theme, cleans up on prune/removeAll, and feeds AppModel's
    /// cold-start fallback before any page reports.
    @MainActor
    func testInstancePageColorSchemeStoreAndEffectiveScheme() {
        let suiteName = "InstancePageColorSchemeStoreTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let store = InstancePageColorSchemeStore(defaults: defaults)
        XCTAssertNil(store.scheme(forInstanceID: "inst_a"))

        // Per-instance persistence across store instances.
        store.record(.dark, forInstanceID: "inst_a")
        store.record(.light, forInstanceID: "inst_b")
        XCTAssertEqual(store.scheme(forInstanceID: "inst_a"), .dark)
        XCTAssertEqual(store.scheme(forInstanceID: "inst_b"), .light)
        XCTAssertNil(store.scheme(forInstanceID: "inst_c"))

        let reloaded = InstancePageColorSchemeStore(defaults: defaults)
        XCTAssertEqual(reloaded.scheme(forInstanceID: "inst_a"), .dark)
        XCTAssertEqual(reloaded.scheme(forInstanceID: "inst_b"), .light)

        // A nil report must not erase the remembered value.
        store.record(nil, forInstanceID: "inst_a")
        XCTAssertEqual(store.scheme(forInstanceID: "inst_a"), .dark)

        // Cold-start AppModel (no open runtime, runtimePageColorScheme == nil)
        // resolves each instance's remembered scheme and nil for unseen ones.
        let appModel = AppModel(defaults: defaults, startsAtLaunch: false)
        XCTAssertNil(appModel.runtimePageColorScheme)
        XCTAssertEqual(appModel.effectivePageColorScheme(forInstanceID: "inst_a"), .dark)
        XCTAssertEqual(appModel.effectivePageColorScheme(forInstanceID: "inst_b"), .light)
        XCTAssertNil(appModel.effectivePageColorScheme(forInstanceID: "inst_first_launch"))

        // Closed alphabet: corrupt or unknown values read as nil and are dropped.
        defaults.set(
            [
                "inst_a": "dark",
                "inst_unknown": "sepia",
                "inst_empty": "",
                "inst_number": 42,
                "": "light",
            ] as [String: Any],
            forKey: InstancePageColorSchemeStore.key
        )
        XCTAssertEqual(store.scheme(forInstanceID: "inst_a"), .dark)
        XCTAssertNil(store.scheme(forInstanceID: "inst_unknown"))
        XCTAssertNil(store.scheme(forInstanceID: "inst_empty"))
        XCTAssertNil(store.scheme(forInstanceID: "inst_number"))
        XCTAssertNil(store.scheme(forInstanceID: ""))

        store.record(.light, forInstanceID: "inst_b")
        let persisted = defaults.dictionary(forKey: InstancePageColorSchemeStore.key) as? [String: String]
        XCTAssertEqual(persisted, ["inst_a": "dark", "inst_b": "light"])

        // Pruning drops departed instances and removes the key when empty.
        store.prune(keeping: ["inst_b"])
        XCTAssertNil(store.scheme(forInstanceID: "inst_a"))
        XCTAssertEqual(store.scheme(forInstanceID: "inst_b"), .light)

        store.removeAll()
        XCTAssertNil(store.scheme(forInstanceID: "inst_b"))
        XCTAssertNil(defaults.object(forKey: InstancePageColorSchemeStore.key))
    }

    /// When a second claimed request arrives for the same operationID, intent,
    /// and owner while the confirmation sheet is already presented on screen,
    /// `requestSystemSchedule` must notify `presented` immediately so a
    /// waiting `device.openRequest` does not hang until user action or expiry.
    @MainActor
    func testRequestSystemScheduleSameOperationIDRaceNotifiesPresentedImmediately() async throws {
        let server = try LocalHTTPServer { request in
            switch (request.method, request.path) {
            case ("GET", "/api/config/auth"):
                return .json("{}")
            case ("GET", "/api/mobile/session"):
                return .json(
                    """
                    {
                      "account": {"id": "account-1", "email": "max@example.com"},
                      "instances": [
                        {"id": "instance-1", "name": "One", "host": "instance-one.example",
                         "url": "https://instance-one.example", "relationship": "owner",
                         "owner_email": "max@example.com", "available": true},
                        {"id": "instance-2", "name": "Two", "host": "instance-two.example",
                         "url": "https://instance-two.example", "relationship": "owner",
                         "owner_email": "max@example.com", "available": true}
                      ]
                    }
                    """
                )
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        addTeardownBlock { server.stop() }

        let suiteName = "SystemScheduleRaceTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        addTeardownBlock { defaults.removePersistentDomain(forName: suiteName) }

        let (directory, store) = try makeStore()
        addTeardownBlock { try? FileManager.default.removeItem(at: directory) }

        let bearer = "bearer-race-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        let linkStore = MemoryDeviceLinkStore()
        linkStore.records = [
            DeviceLinkRecord(
                accountID: "account-1",
                instanceID: "instance-1",
                origin: "https://instance-one.example",
                installationID: "installation-race",
                current: DeviceLinkCredential(
                    bearer: bearer,
                    deviceID: "dev_1",
                    linkEpoch: testEpoch(3),
                    shellVersion: "2.0 (100)"
                ),
                candidate: nil
            )
        ]
        let channel = FakeDeviceChannel()
        // A held claim supplies a suspension point while the instance is open.
        channel.latency = .milliseconds(100)
        channel.respond = { request in
            switch request.path {
            case .manifest:
                return DeviceChannelResponse(
                    status: 200,
                    body: ["device_channel": 1, "device_id": "dev_1", "link_epoch": testEpoch(3)],
                    retryAfter: nil
                )
            case .claim:
                return DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
            case .result:
                return DeviceChannelResponse(status: 200, body: ["state": "done"], retryAfter: nil)
            default:
                return DeviceChannelResponse(status: 200, body: ["ok": true], retryAfter: nil)
            }
        }

        let platform = SystemSchedulePlatformSpy()
        let transport = StandInDirectTransport()
        transport.currentPath = .relay
        transport.onSelect = { _, report in report(.usable(generation: "fixture")) }
        let appModel = AppModel(
            defaults: defaults,
            controlPlane: MobileControlPlaneConfiguration(testBaseURL: baseURL),
            directTransport: transport,
            pushKeychain: InMemoryPushKeychainStore(),
            pushGenerationStore: InMemoryPushGenerationStore(),
            pushInstallationMarker: InMemoryPushInstallationMarkerStore(),
            pushNotificationCenter: SystemScheduleRaceNotificationCenter(),
            systemSchedulePlatform: platform,
            systemScheduleStore: store,
            systemScheduleNow: { self.now },
            runtimeOpenTiming: WebKitReadiness.LaunchTolerantTiming(),
            badgeCenter: SystemScheduleRaceBadgeCenter(),
            deviceLinkStore: linkStore,
            deviceChannelClient: channel,
            deviceResultStore: DeviceResultMemoryStore(),
            deviceChannelEnabled: true
        )

        try await WebKitReadiness.waitForSignedInFixture(
            appModel,
            accountID: "account-1",
            instanceIDs: ["instance-1", "instance-2"],
            requests: server.requests,
            budget: WebKitReadiness.launchedTransportOperation
        )

        // The selected instance establishes the secure route before confirming the link.
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-1")
        let confirmDeadline = ContinuousClock().now.advanced(by: .seconds(10))
        while !channel.requests.contains(where: { $0.path == .claim }) {
            guard ContinuousClock().now < confirmDeadline else {
                XCTFail("Timed out waiting for seeded device link confirmation")
                return
            }
            try await Task.sleep(for: .milliseconds(20))
        }

        let owner = try XCTUnwrap(store.managementOwner(accountID: "account-1"))
        // Initial `authenticated(accountID:instanceIDs:)` on sign-in advances `eraseGeneration` from 0 to 1.
        let link = DeviceLinkUse(
            accountID: "account-1",
            instanceID: "instance-1",
            origin: "https://instance-one.example",
            bearer: bearer,
            deviceID: "dev_1",
            linkEpoch: testEpoch(3),
            generation: 1
        )
        let context = SystemScheduleContext(owner: owner, link: link)
        let firstRequest = makeRequest(requestID: "dreq_11111111111111111111111111111111", operationID: "op-race-1")
        let secondRequest = makeRequest(requestID: "dreq_22222222222222222222222222222222", operationID: "op-race-1")

        var firstPresented = false
        let firstTask = Task { @MainActor in
            await appModel.requestSystemSchedule(
                firstRequest,
                admission: .authorized(context),
                presented: { firstPresented = true }
            )
        }
        for _ in 0..<200 where !(firstPresented && appModel.systemScheduleConfirmation != nil) {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(firstPresented)
        let confirmation = try XCTUnwrap(appModel.systemScheduleConfirmation)

        // Second request with same operationID/intent/owner but different requestID joins the live sheet.
        var secondPresented = false
        let secondTask = Task { @MainActor in
            await appModel.requestSystemSchedule(
                secondRequest,
                admission: .authorized(context),
                presented: { secondPresented = true }
            )
        }
        for _ in 0..<200 where !secondPresented {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(
            secondPresented,
            "joining an already-presented same-operationID sheet must notify presented immediately"
        )
        XCTAssertNotNil(appModel.systemScheduleConfirmation, "sheet is still awaiting user decision")

        appModel.denySystemSchedule(id: confirmation.id)
        let firstReceipt = await firstTask.value
        let secondReceipt = await secondTask.value
        XCTAssertEqual(firstReceipt["state"] as? String, SystemScheduleState.userDenied.rawValue)
        XCTAssertEqual(secondReceipt["state"] as? String, SystemScheduleState.userDenied.rawValue)
    }

    private func contractVectors() throws -> [String: Any] {
        let url = try XCTUnwrap(
            Bundle(for: Self.self).url(forResource: "system_schedule_contract_vectors", withExtension: "json")
        )
        return try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: url))
                as? [String: Any]
        )
    }

    private func parseVectorDate(_ value: String) throws -> Date {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return try XCTUnwrap(formatter.date(from: value))
    }

    private func canonicalJSON(_ value: Any) throws -> Data {
        try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])
    }

    private func validParams() -> [String: Any] {
        [
            "requestId": "request-1",
            "operationId": "operation-1",
            "kind": "alarm",
            "title": "  Take medicine  ",
            "fireAt": "2027-01-15T19:30:00+08:00",
            "timeZone": "Asia/Shanghai",
            "recurrence": NSNull(),
            "instanceId": "instance-1",
            "sessionId": "session-1",
            "expiresAt": "2027-01-15T19:35:00+08:00",
        ]
    }

    private func makeRequest(
        requestID: String = "request-1",
        operationID: String = "operation-1",
        instanceID: String = "instance-1",
        kind: SystemScheduleKind = .alarm,
        expiresAt: Date? = nil
    ) -> SystemScheduleRequest {
        SystemScheduleRequest(
            requestID: requestID,
            operationID: operationID,
            kind: kind,
            title: "Take medicine",
            fireAt: now.addingTimeInterval(3_600),
            timeZoneIdentifier: "UTC",
            instanceID: instanceID,
            sessionID: "session-1",
            expiresAt: expiresAt ?? now.addingTimeInterval(300)
        )
    }

    private func makeCancelRequest(
        requestID: String = "cancel-1",
        kind: SystemScheduleKind = .alarm,
        purpose: SystemScheduleCancelPurpose = .user
    ) -> SystemScheduleCancelRequest {
        SystemScheduleCancelRequest(
            requestID: requestID,
            operationID: "operation-1",
            kind: kind,
            purpose: purpose
        )
    }

    private func makeContext(
        owner: SystemScheduleManagementOwner = SystemScheduleManagementOwner(
            accountID: "account-1",
            ownerEpoch: "owner-epoch-1"
        ),
        instanceID: String = "instance-1",
        runtimeIdentity: Int = 7,
        navigationEpoch: Int = 11
    ) -> SystemScheduleContext {
        SystemScheduleContext(
            owner: owner,
            instanceID: instanceID,
            origin: "https://instance-one.example",
            runtimeIdentity: runtimeIdentity,
            navigationEpoch: navigationEpoch
        )
    }

    private func cleanupPendingRecord(
        request: SystemScheduleRequest,
        owner: SystemScheduleManagementOwner,
        systemIdentifier: String,
        updatedAt: Date
    ) -> StoredSystemSchedule {
        StoredSystemSchedule(
            operationID: request.operationID,
            owner: owner,
            intent: StoredSystemScheduleIntent(request: request),
            systemIdentifier: systemIdentifier,
            authorization: .authorized,
            lifecycle: .managedCleanupPending,
            effectMayExist: true,
            generation: 1,
            createState: .cancelled,
            lastError: nil,
            updatedAt: updatedAt
        )
    }

    @MainActor
    private func makeStore() throws -> (
        directory: URL,
        store: FileSystemSystemScheduleStore
    ) {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(
            "SystemScheduleTests.\(UUID().uuidString)",
            isDirectory: true
        )
        try FileManager.default.createDirectory(
            at: directory,
            withIntermediateDirectories: true
        )
        return (
            directory,
            FileSystemSystemScheduleStore(
                fileURL: directory.appendingPathComponent("ledger.json")
            )
        )
    }

    @MainActor
    private func eventually(
        _ condition: @escaping @MainActor () -> Bool,
        attempts: Int = 1_000
    ) async {
        for _ in 0..<attempts {
            if condition() { return }
            await Task.yield()
        }
        XCTFail("Condition did not become true")
    }
}

private final class ScheduleEventStoreWithoutOSWrites: EKEventStore {
    private(set) var calendarCalls = 0
    private(set) var saveCalls = 0

    override func requestFullAccessToReminders() async throws -> Bool {
        false
    }

    override func defaultCalendarForNewReminders() -> EKCalendar? {
        calendarCalls += 1
        return nil
    }

    override func save(_ reminder: EKReminder, commit: Bool) throws {
        saveCalls += 1
        throw CocoaError(.fileWriteNoPermission)
    }
}

@MainActor
private final class SystemSchedulePlatformSpy: SystemSchedulePlatforming {
    var scheduleCalls = 0
    var scheduleWriteCalls = 0
    var cancelCalls = 0
    var cancelWriteCalls = 0
    var cancelSystemIdentifiers: [String] = []
    var existenceCalls = 0
    var alarmAuthorization: SystemScheduleAuthorization = .authorized
    var remindersAuthorization: SystemScheduleAuthorization = .authorized
    var scheduleResult: Result<
        SystemScheduleSubmission,
        SystemSchedulePlatformFailure
    >?
    var cancelResult: Result<
        SystemScheduleAuthorization,
        SystemSchedulePlatformFailure
    > = .success(.authorized)
    var existenceResults: [SystemScheduleExistence] = []
    var suspendExistence = false
    var onBeforeScheduleWrite: (() -> Void)?
    var onScheduleWrite: (() -> Void)?
    var onBeforeCancelWrite: (() -> Void)?
    var suspendScheduleAfterWrite = false
    var onScheduleSuspended: (() -> Void)?
    var suspendBeforeScheduleWrite = false
    var onPermissionSuspended: (() -> Void)?
    var suspendCancelAfterWrite = false
    var onCancelSuspended: (() -> Void)?
    var respectSystemItems = false
    private var permissionContinuation: CheckedContinuation<Void, Never>?
    private var cancelContinuation: CheckedContinuation<Void, Never>?
    private(set) var systemItems: Set<String> = []
    private var suspendedIdentifier: String?
    private var suspendedExistence: CheckedContinuation<
        SystemScheduleExistence,
        Never
    >?
    private var suspendedExistenceResult: SystemScheduleExistence?
    private var suspendedSchedule: CheckedContinuation<
        Result<SystemScheduleSubmission, SystemSchedulePlatformFailure>,
        Never
    >?
    private var suspendedScheduleResult: Result<
        SystemScheduleSubmission,
        SystemSchedulePlatformFailure
    >?

    var hasSuspendedExistence: Bool { suspendedExistence != nil }
    var hasSuspendedSchedule: Bool { suspendedSchedule != nil }

    func capabilities() -> SystemScheduleCapabilities {
        SystemScheduleCapabilities(
            iosVersion: "26.6.2",
            alarmKitAvailable: true,
            alarmAuthorization: alarmAuthorization,
            remindersAvailable: true,
            remindersAuthorization: remindersAuthorization,
            supportedKinds: [.alarm, .reminder]
        )
    }

    func systemIdentifier(
        for request: SystemScheduleRequest,
        owner: SystemScheduleManagementOwner
    ) -> String {
        "system-\(owner.ownerEpoch)-\(request.instanceID)-\(request.operationID)"
    }

    func existence(
        kind: SystemScheduleKind,
        systemIdentifier: String
    ) async -> SystemScheduleExistence {
        existenceCalls += 1
        let result: SystemScheduleExistence
        if !existenceResults.isEmpty {
            result = existenceResults.removeFirst()
        } else {
            result = .absentConclusive(authorization(for: kind))
        }
        if suspendExistence {
            suspendedExistenceResult = result
            return await withCheckedContinuation { continuation in
                suspendedExistence = continuation
            }
        }
        return result
    }

    func resumeExistence() {
        let continuation = suspendedExistence
        let result = suspendedExistenceResult
        suspendedExistence = nil
        suspendedExistenceResult = nil
        suspendExistence = false
        continuation?.resume(
            returning: result ?? .unknown(.staleContext)
        )
    }

    func schedule(
        _ request: SystemScheduleRequest,
        systemIdentifier: String,
        stillCurrent: @escaping @MainActor () -> Bool
    ) async -> Result<SystemScheduleSubmission, SystemSchedulePlatformFailure> {
        scheduleCalls += 1
        if suspendBeforeScheduleWrite {
            await withCheckedContinuation { continuation in
                permissionContinuation = continuation
                onPermissionSuspended?()
            }
        }
        onBeforeScheduleWrite?()
        guard stillCurrent() else {
            return .failure(.staleContext)
        }
        scheduleWriteCalls += 1
        onScheduleWrite?()
        let result = scheduleResult ?? .success(
            SystemScheduleSubmission(
                systemIdentifier: systemIdentifier,
                authorization: authorization(for: request.kind)
            )
        )
        if suspendScheduleAfterWrite {
            suspendedScheduleResult = result
            suspendedIdentifier = systemIdentifier
            return await withCheckedContinuation { continuation in
                suspendedSchedule = continuation
                onScheduleSuspended?()
            }
        }
        if case .success = result { systemItems.insert(systemIdentifier) }
        return result
    }

    func resumeSchedule() {
        let continuation = suspendedSchedule
        let result = suspendedScheduleResult
        if case .success = result, let suspendedIdentifier {
            systemItems.insert(suspendedIdentifier)
        }
        self.suspendedIdentifier = nil
        suspendedSchedule = nil
        suspendedScheduleResult = nil
        continuation?.resume(returning: result ?? .failure(.staleContext))
    }

    func cancel(
        kind: SystemScheduleKind,
        systemIdentifier: String,
        stillAuthorized: @escaping @MainActor () -> Bool
    ) async -> Result<SystemScheduleAuthorization, SystemSchedulePlatformFailure> {
        cancelCalls += 1
        cancelSystemIdentifiers.append(systemIdentifier)
        onBeforeCancelWrite?()
        guard stillAuthorized() else {
            return .failure(.staleContext)
        }
        if !respectSystemItems || systemItems.contains(systemIdentifier) { cancelWriteCalls += 1 }
        if case .success = cancelResult { systemItems.remove(systemIdentifier) }
        if suspendCancelAfterWrite {
            await withCheckedContinuation { continuation in
                cancelContinuation = continuation
                onCancelSuspended?()
            }
        }
        return cancelResult
    }

    func resumePermission() {
        let continuation = permissionContinuation
        permissionContinuation = nil
        suspendBeforeScheduleWrite = false
        continuation?.resume()
    }

    func resumeCancel() {
        let continuation = cancelContinuation
        cancelContinuation = nil
        suspendCancelAfterWrite = false
        continuation?.resume()
    }

    private func authorization(
        for kind: SystemScheduleKind
    ) -> SystemScheduleAuthorization {
        kind == .alarm ? alarmAuthorization : remindersAuthorization
    }
}

@MainActor
private final class SystemScheduleStoreSpy: SystemScheduleStoring {
    var failOnSaveCalls: Set<Int>
    var failAfterSaveCalls: Set<Int> = []
    private(set) var activeOwner: SystemScheduleManagementOwner?
    private var saveCalls = 0
    private var ownerGeneration = 1
    private var records: [StoredSystemSchedule] = []

    init(
        activeOwner: SystemScheduleManagementOwner?,
        failOnSaveCalls: Set<Int> = []
    ) {
        self.activeOwner = activeOwner
        self.failOnSaveCalls = failOnSaveCalls
    }

    var isAvailable: Bool { true }
    var installationID: String? { "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" }
    private(set) var persistenceState: SystemSchedulePersistenceState = .ready
    private var pendingRecord: StoredSystemSchedule?

    func retryCommit() -> Bool {
        guard let pendingRecord else { return true }
        return save(pendingRecord)
    }

    /// Drop only the in-memory candidate to model an interruption before
    /// rename. The retained records are the spy's prior committed snapshot.
    func simulateProcessRestartBeforeRename() {
        pendingRecord = nil
        persistenceState = .ready
    }

    func managementOwner(accountID: String) -> SystemScheduleManagementOwner? {
        if activeOwner?.accountID == accountID {
            return activeOwner
        }
        if activeOwner != nil {
            _ = detachActiveOwner()
        }
        ownerGeneration += 1
        let owner = SystemScheduleManagementOwner(
            accountID: accountID,
            ownerEpoch: "owner-epoch-\(ownerGeneration)"
        )
        activeOwner = owner
        return owner
    }

    func isActive(owner: SystemScheduleManagementOwner) -> Bool {
        activeOwner == owner
    }

    func record(
        operationID: String,
        instanceID: String,
        owner: SystemScheduleManagementOwner
    ) -> StoredSystemSchedule? {
        records.first {
            $0.operationID == operationID
                && $0.intent.instanceID == instanceID
                && $0.owner == owner
        }
    }

    func latestRecord(
        operationID: String,
        instanceID: String
    ) -> StoredSystemSchedule? {
        records
            .filter {
                $0.operationID == operationID
                    && $0.intent.instanceID == instanceID
            }
            .max(by: { $0.updatedAt < $1.updatedAt })
    }

    func cleanupRecords() -> [StoredSystemSchedule] {
        records
            .filter {
                [.managedCleanupPending, .detachedCleanupPending]
                    .contains($0.lifecycle)
            }
            .sorted(by: { $0.updatedAt < $1.updatedAt })
    }

    func save(_ record: StoredSystemSchedule) -> Bool {
        saveCalls += 1
        if failOnSaveCalls.contains(saveCalls) {
            pendingRecord = record
            persistenceState = .writeFailed
            return false
        }
        if let existing = records.first(where: {
            $0.operationID == record.operationID
                && $0.intent.instanceID == record.intent.instanceID
                && $0.owner == record.owner
        }), existing.lifecycle.isDetached, !record.lifecycle.isDetached {
            return false
        }
        records.removeAll {
            $0.operationID == record.operationID
                && $0.intent.instanceID == record.intent.instanceID
                && $0.owner == record.owner
        }
        records.append(record)
        let succeeded = !failAfterSaveCalls.contains(saveCalls)
        pendingRecord = succeeded ? nil : record
        persistenceState = succeeded ? .ready : .writeFailed
        return succeeded
    }

    @discardableResult
    func detachActiveOwner() -> Bool {
        guard let activeOwner else { return true }
        return detach(activeOwner)
    }

    @discardableResult
    func detachActiveOwner(unlessAccountID accountID: String) -> Bool {
        guard let activeOwner else { return true }
        guard activeOwner.accountID != accountID else { return true }
        return detach(activeOwner)
    }

    private func detach(_ owner: SystemScheduleManagementOwner) -> Bool {
        activeOwner = nil
        for index in records.indices
            where records[index].owner == owner
        {
            switch records[index].lifecycle {
            case .managedScheduled:
                records[index].lifecycle = .detachedRetained
            case .reserved:
                records[index].lifecycle = .closedNoItem
                records[index].effectMayExist = false
            case .creatingUnknown, .managedCleanupPending:
                records[index].lifecycle = .detachedCleanupPending
                records[index].effectMayExist = true
            case .detachedRetained, .detachedCleanupPending,
                    .closedNoItem, .closedRemoved, .detachedCleaned,
                    .detachedAbsent:
                break
            }
            records[index].generation += 1
            records[index].updatedAt = Date()
        }
        return true
    }
}

/// Faults replace actual filesystem operations while every successful call
/// delegates to the production implementation and uses real temporary files.
@MainActor
final class FaultingSystemScheduleFileIO: SystemScheduleFileIO {
    enum Checkpoint {
        case beforeFileSync
        case beforeRename
        case beforeDirectorySync
        case beforeParentDirectorySync
        case beforeColdOpenSync
    }

    private let checkpoint: ((Checkpoint) throws -> Void)?
    private let beforeRename: (() throws -> Void)?
    /// Runs as the ledger is read (the commit barrier's re-read included).
    var onRead: (() -> Void)?
    private var awaitingFinalDirectorySync = false

    init(
        fileManager: FileManager = .default,
        checkpoint: ((Checkpoint) throws -> Void)? = nil,
        beforeRename: (() throws -> Void)? = nil
    ) {
        self.checkpoint = checkpoint
        self.beforeRename = beforeRename
        super.init(fileManager: fileManager)
    }

    override func ensureDurableDirectory(_ directory: URL) throws {
        awaitingFinalDirectorySync = false
        try super.ensureDurableDirectory(directory)
    }

    override func readData(at url: URL) throws -> Data {
        onRead?()
        return try super.readData(at: url)
    }

    override func syncFile(_ descriptor: Int32) throws {
        try checkpoint?(.beforeFileSync)
        try super.syncFile(descriptor)
    }

    override func syncExistingFile(_ url: URL) throws {
        awaitingFinalDirectorySync = false
        try checkpoint?(.beforeColdOpenSync)
        try super.syncExistingFile(url)
        awaitingFinalDirectorySync = true
    }

    override func replaceAtomically(temporaryURL: URL, destinationURL: URL) throws {
        try checkpoint?(.beforeRename)
        try beforeRename?()
        try super.replaceAtomically(temporaryURL: temporaryURL, destinationURL: destinationURL)
        awaitingFinalDirectorySync = true
    }

    override func syncDirectory(_ directory: URL) throws {
        if awaitingFinalDirectorySync { try checkpoint?(.beforeDirectorySync) }
        try super.syncDirectory(directory)
        awaitingFinalDirectorySync = false
    }

    override func syncParentDirectory(of directory: URL) throws {
        try checkpoint?(.beforeParentDirectorySync)
        try super.syncParentDirectory(of: directory)
    }
}

private final class BoundaryListingFileManager: FileManager, @unchecked Sendable {
    var failListing = false
    override func contentsOfDirectory(at url: URL,
        includingPropertiesForKeys keys: [URLResourceKey]?,
        options mask: FileManager.DirectoryEnumerationOptions = []) throws -> [URL] {
        if failListing { throw CocoaError(.fileReadNoPermission) }
        return try super.contentsOfDirectory(at: url, includingPropertiesForKeys: keys, options: mask)
    }
}

private final class SystemScheduleRaceNotificationCenter: PushNotificationCentering {
    func authorizationStatus() async -> UNAuthorizationStatus { .notDetermined }
    func deliveredNotifications() async -> [PushNotificationCenterEntry] { [] }
    func pendingNotificationRequests() async -> [PushNotificationCenterEntry] { [] }
    func removeDeliveredNotifications(withIdentifiers identifiers: [String]) {}
    func removePendingNotificationRequests(withIdentifiers identifiers: [String]) {}
}

private final class SystemScheduleRaceBadgeCenter: AppBadgeCentering {
    func badgeAllowed() async -> Bool { true }
    func setBadgeCount(_ count: Int) async throws {}
}
