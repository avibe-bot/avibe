//! Admission to expensive handshakes, before crypto or an application connection.
//! Source IPs are in-memory accounting keys only; never emit them in diagnostics.
use std::{
    collections::{HashMap, VecDeque},
    net::IpAddr,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

const SOURCE_SLOTS: usize = 256;
const MAX_HANDSHAKES: usize = 16;
const MAX_HANDSHAKES_PER_SOURCE: usize = 4;
const SOURCE_BURST: f64 = 8.0;
const GLOBAL_BURST: f64 = 32.0;
const STALE_AFTER: Duration = Duration::from_secs(60);

struct Bucket {
    tokens: f64,
    updated: Instant,
}

impl Bucket {
    fn new(capacity: f64, now: Instant) -> Self {
        Self {
            tokens: capacity,
            updated: now,
        }
    }

    fn refill(&mut self, now: Instant, capacity: f64, per_second: f64) {
        self.tokens = (self.tokens + now.duration_since(self.updated).as_secs_f64() * per_second)
            .min(capacity);
        self.updated = now;
    }
}

struct Source {
    bucket: Bucket,
    active: usize,
    last_attempt: Instant,
}

struct State {
    global: Bucket,
    active: usize,
    sources: HashMap<Option<IpAddr>, Source>,
}

#[derive(Clone)]
pub struct HandshakeLimit(Arc<Mutex<State>>);

pub struct HandshakePermit {
    limit: HandshakeLimit,
    source: Option<IpAddr>,
}

impl HandshakeLimit {
    pub fn new() -> Self {
        Self(Arc::new(Mutex::new(State {
            global: Bucket::new(GLOBAL_BURST, Instant::now()),
            active: 0,
            sources: HashMap::new(),
        })))
    }

    #[cfg(test)]
    fn acquire(&self, source: IpAddr) -> Option<HandshakePermit> {
        self.acquire_source(Some(source))
    }

    // All arrivals via the single authorized relay share one source budget.
    pub fn acquire_source(&self, source: Option<IpAddr>) -> Option<HandshakePermit> {
        // One LAN prefix must not get a fresh budget for every temporary IPv6
        // address. IPv4 remains /32; IPv6 accounting is /64.
        let source = source.map(|source| match source {
            IpAddr::V6(address) => {
                let mut bytes = address.octets();
                bytes[8..].fill(0);
                IpAddr::V6(bytes.into())
            }
            address => address,
        });
        let now = Instant::now();
        let mut state = self.0.lock().expect("handshake accounting poisoned");
        state.global.refill(now, GLOBAL_BURST, 8.0);
        if state.active >= MAX_HANDSHAKES || state.global.tokens < 1.0 {
            return None;
        }
        if !state.sources.contains_key(&source) {
            // Do not evict recent counters: changing source addresses must not
            // reset somebody else's budget. Saturation fails closed for new IPs.
            state.sources.retain(|_, entry| {
                entry.active != 0 || now.duration_since(entry.last_attempt) < STALE_AFTER
            });
            if state.sources.len() >= SOURCE_SLOTS {
                return None;
            }
        }
        let entry = state.sources.entry(source).or_insert_with(|| Source {
            bucket: Bucket::new(SOURCE_BURST, now),
            active: 0,
            last_attempt: now,
        });
        entry.last_attempt = now;
        entry.bucket.refill(now, SOURCE_BURST, 1.0);
        if entry.active >= MAX_HANDSHAKES_PER_SOURCE || entry.bucket.tokens < 1.0 {
            return None;
        }
        entry.bucket.tokens -= 1.0;
        entry.active += 1;
        state.global.tokens -= 1.0;
        state.active += 1;
        Some(HandshakePermit {
            limit: self.clone(),
            source,
        })
    }
}

impl Drop for HandshakePermit {
    fn drop(&mut self) {
        let mut state = self.limit.0.lock().expect("handshake accounting poisoned");
        state.active -= 1;
        if let Some(source) = state.sources.get_mut(&self.source) {
            source.active -= 1;
        }
    }
}

/// How long the relay's copy of a first packet is expected after its sender
/// connected by an address. A first packet waits at most three seconds for its
/// relay in the pinned client before it is dropped there.
const COPY_EXPECTED: Duration = Duration::from_secs(3);
const COPY_KEYS: usize = 64;
const COPIES_PER_KEY: usize = 8;

type Expected = HashMap<[u8; 32], VecDeque<Instant>>;

/// For each key, the moments at which a handshake by an address finished here
/// whose relay copy may still arrive.
///
/// A device sends its first packet by every way it has. When the copy by the
/// relay arrives after the device is already connected by an address, it belongs
/// to a handshake the device has left; started, it would stand until the
/// deadline in the relay's one budget. So each admitted handshake by an address
/// adds one expected copy, for three seconds, and each relay arrival of that key
/// that passed the relay and admission checks takes the oldest one and gets no
/// answer. This estimates; it cannot tell a copy from a dial. While a copy is
/// expected that does not arrive, a real dial by the relay and its
/// retransmissions are taken for it, at most until three seconds after the last
/// handshake by an address.
#[derive(Clone, Default)]
pub struct ExpectedCopies(Arc<Mutex<Expected>>);

impl ExpectedCopies {
    /// An admitted handshake of this key by an address has finished.
    pub fn note(&self, key: [u8; 32]) {
        let mut keys = self.0.lock().expect("expected copies poisoned");
        Self::note_at(&mut keys, key, Instant::now());
    }

    /// Whether a relay arrival of this key is taken for an expected copy. That
    /// copy is then no longer expected.
    pub fn take(&self, key: &[u8; 32]) -> bool {
        let mut keys = self.0.lock().expect("expected copies poisoned");
        Self::take_at(&mut keys, key, Instant::now())
    }

    fn fresh(at: &Instant, now: Instant) -> bool {
        now.saturating_duration_since(*at) < COPY_EXPECTED
    }

    fn note_at(keys: &mut Expected, key: [u8; 32], now: Instant) {
        keys.retain(|_, moments| {
            moments.retain(|at| Self::fresh(at, now));
            !moments.is_empty()
        });
        // Full of keys that connected within three seconds: a newcomer is not
        // remembered, and its relay copy is then treated as any first packet.
        if keys.len() >= COPY_KEYS && !keys.contains_key(&key) {
            return;
        }
        let moments = keys.entry(key).or_default();
        if moments.len() == COPIES_PER_KEY {
            moments.pop_front();
        }
        moments.push_back(now);
    }

    fn take_at(keys: &mut Expected, key: &[u8; 32], now: Instant) -> bool {
        let Some(moments) = keys.get_mut(key) else {
            return false;
        };
        moments.retain(|at| Self::fresh(at, now));
        let taken = moments.pop_front().is_some();
        if moments.is_empty() {
            keys.remove(key);
        }
        taken
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn each_handshake_by_an_address_expects_one_relay_copy_for_three_seconds() {
        let mut keys = Expected::new();
        let start = Instant::now();
        let after = |millis: u64| start + Duration::from_millis(millis);
        assert!(!ExpectedCopies::take_at(&mut keys, &[1; 32], start));
        ExpectedCopies::note_at(&mut keys, [1; 32], start);
        assert!(!ExpectedCopies::take_at(&mut keys, &[2; 32], start));
        // One handshake, one copy: the arrival after it is a dial of its own.
        assert!(ExpectedCopies::take_at(&mut keys, &[1; 32], after(2999)));
        assert!(!ExpectedCopies::take_at(&mut keys, &[1; 32], after(2999)));
        assert!(keys.is_empty());
        // After three seconds no copy is expected any more.
        ExpectedCopies::note_at(&mut keys, [1; 32], start);
        assert!(!ExpectedCopies::take_at(&mut keys, &[1; 32], after(3000)));
        assert!(keys.is_empty());
        // Each expectation ends by its own three seconds: a later handshake
        // does not keep an earlier one's copy expected.
        for millis in [0, 100, 2000] {
            ExpectedCopies::note_at(&mut keys, [3; 32], after(millis));
        }
        assert!(ExpectedCopies::take_at(&mut keys, &[3; 32], after(3050)));
        assert!(ExpectedCopies::take_at(&mut keys, &[3; 32], after(3050)));
        assert!(!ExpectedCopies::take_at(&mut keys, &[3; 32], after(3050)));
        // Never more than eight for one key.
        for _ in 0..20 {
            ExpectedCopies::note_at(&mut keys, [4; 32], start);
        }
        let taken = (0..20)
            .filter(|_| ExpectedCopies::take_at(&mut keys, &[4; 32], start))
            .count();
        assert_eq!(taken, 8);
    }

    #[test]
    fn expected_copies_remember_sixty_four_keys_and_skip_the_next() {
        let mut keys = Expected::new();
        let start = Instant::now();
        let after = |seconds: u64| start + Duration::from_secs(seconds);
        for byte in 0..64 {
            ExpectedCopies::note_at(&mut keys, [byte; 32], start);
        }
        ExpectedCopies::note_at(&mut keys, [200; 32], after(1));
        assert!(!ExpectedCopies::take_at(&mut keys, &[200; 32], after(1)));
        // A key that is remembered is counted on, also when the list is full.
        ExpectedCopies::note_at(&mut keys, [63; 32], after(1));
        assert!(ExpectedCopies::take_at(&mut keys, &[63; 32], after(1)));
        assert!(ExpectedCopies::take_at(&mut keys, &[63; 32], after(1)));
        // Sixty-three are still expected and the list is still full for a newcomer.
        ExpectedCopies::note_at(&mut keys, [63; 32], after(2));
        ExpectedCopies::note_at(&mut keys, [201; 32], after(2));
        assert_eq!(keys.len(), 64);
        assert!(!ExpectedCopies::take_at(&mut keys, &[201; 32], after(2)));
        // Once the others have aged out, without having been taken, the newcomer is remembered.
        ExpectedCopies::note_at(&mut keys, [200; 32], after(4));
        assert_eq!(keys.len(), 2);
        assert!(ExpectedCopies::take_at(&mut keys, &[200; 32], after(4)));
    }

    #[test]
    fn handshake_concurrency_is_bounded_and_recovers_when_a_task_ends() {
        let limit = HandshakeLimit::new();
        let source = "127.0.0.1".parse().unwrap();
        let mut permits = Vec::new();
        for _ in 0..4 {
            permits.push(limit.acquire(source).expect("below source cap"));
        }
        assert!(limit.acquire(source).is_none());
        permits.pop();
        permits.push(limit.acquire(source).expect("released source slot"));
        for address in ["127.0.0.2", "127.0.0.3", "127.0.0.4"] {
            for _ in 0..4 {
                permits.push(
                    limit
                        .acquire(address.parse().unwrap())
                        .expect("below global cap"),
                );
            }
        }
        assert!(limit.acquire("127.0.0.5".parse().unwrap()).is_none());
        drop(permits);
        assert!(limit.acquire("127.0.0.5".parse().unwrap()).is_some());
    }

    #[test]
    fn temporary_ipv6_addresses_share_the_prefix_budget() {
        let limit = HandshakeLimit::new();
        for index in 1..=8 {
            drop(
                limit
                    .acquire(format!("2001:db8:1:2::{index}").parse().unwrap())
                    .expect("source burst"),
            );
        }
        assert!(
            limit
                .acquire("2001:db8:1:2::ffff".parse().unwrap())
                .is_none()
        );
        assert!(limit.acquire("2001:db8:1:3::1".parse().unwrap()).is_some());
    }

    #[test]
    fn closing_connections_does_not_reset_the_source_rate_budget() {
        let limit = HandshakeLimit::new();
        let source = "127.0.0.1".parse().unwrap();
        for _ in 0..8 {
            drop(limit.acquire(source).expect("within source burst"));
        }
        assert!(limit.acquire(source).is_none());
        assert!(limit.acquire("127.0.0.2".parse().unwrap()).is_some());
    }
}
