//! Admission to expensive handshakes, before crypto or an application connection.
//! Source IPs are in-memory accounting keys only; never emit them in diagnostics.
use std::{
    collections::HashMap,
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
const COPIES_PER_KEY: u8 = 8;

/// For each key, how many handshakes by an address have just finished here
/// whose relay copy has not arrived yet.
///
/// A device sends its first packet by every way it has. When the copy by the
/// relay arrives after the device is already connected by an address, it belongs
/// to a handshake the device has left; started, it would stand until the
/// deadline in the relay's one budget. So each handshake by an address lets the
/// next relay arrival of its key pass without an answer, once. A real dial by
/// the relay that is taken for such a copy is sent again by QUIC about a second
/// later and is then taken.
#[derive(Clone, Default)]
pub struct ExpectedCopies(Arc<Mutex<HashMap<[u8; 32], (Instant, u8)>>>);

impl ExpectedCopies {
    /// A handshake of this key by an address has finished.
    pub fn note(&self, key: [u8; 32]) {
        self.note_at(key, Instant::now());
    }

    /// Whether a relay arrival of this key is taken for an expected copy. It is
    /// then no longer expected.
    pub fn take(&self, key: &[u8; 32]) -> bool {
        self.take_at(key, Instant::now())
    }

    fn note_at(&self, key: [u8; 32], now: Instant) {
        let mut keys = self.0.lock().expect("expected copies poisoned");
        keys.retain(|_, (at, _)| now.duration_since(*at) < COPY_EXPECTED);
        if let Some((at, copies)) = keys.get_mut(&key) {
            *at = now;
            *copies = (*copies + 1).min(COPIES_PER_KEY);
        } else if keys.len() < COPY_KEYS {
            // Full of keys that connected within three seconds: a newcomer is not
            // remembered, and its relay copy is then treated as any first packet.
            keys.insert(key, (now, 1));
        }
    }

    fn take_at(&self, key: &[u8; 32], now: Instant) -> bool {
        let mut keys = self.0.lock().expect("expected copies poisoned");
        let Some((at, copies)) = keys.get_mut(key) else {
            return false;
        };
        if now.duration_since(*at) >= COPY_EXPECTED {
            keys.remove(key);
            return false;
        }
        *copies -= 1;
        if *copies == 0 {
            keys.remove(key);
        }
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn each_handshake_by_an_address_lets_one_relay_arrival_of_its_key_pass_unanswered() {
        let copies = ExpectedCopies::default();
        let start = Instant::now();
        assert!(!copies.take_at(&[1; 32], start));
        copies.note_at([1; 32], start);
        assert!(!copies.take_at(&[2; 32], start));
        // One handshake, one copy: the arrival after it is a dial of its own.
        assert!(copies.take_at(&[1; 32], start + Duration::from_millis(2999)));
        assert!(!copies.take_at(&[1; 32], start + Duration::from_millis(2999)));
        // After three seconds no copy is expected any more.
        copies.note_at([1; 32], start);
        assert!(!copies.take_at(&[1; 32], start + Duration::from_secs(3)));
        // Three handshakes in a row, three copies, counted from the last.
        for millis in [0, 100, 200] {
            copies.note_at([3; 32], start + Duration::from_millis(millis));
        }
        for _ in 0..3 {
            assert!(copies.take_at(&[3; 32], start + Duration::from_millis(3100)));
        }
        assert!(!copies.take_at(&[3; 32], start + Duration::from_millis(3100)));
        // Never more than eight for one key.
        for _ in 0..20 {
            copies.note_at([4; 32], start);
        }
        let taken = (0..20).filter(|_| copies.take_at(&[4; 32], start)).count();
        assert_eq!(taken, 8);
    }

    #[test]
    fn expected_copies_remember_sixty_four_keys_and_skip_the_next() {
        let copies = ExpectedCopies::default();
        let start = Instant::now();
        for byte in 0..64 {
            copies.note_at([byte; 32], start);
        }
        copies.note_at([200; 32], start + Duration::from_secs(1));
        assert!(!copies.take_at(&[200; 32], start + Duration::from_secs(1)));
        // A key that is remembered is counted on, also when the list is full.
        copies.note_at([63; 32], start + Duration::from_secs(1));
        assert!(copies.take_at(&[63; 32], start + Duration::from_secs(1)));
        assert!(copies.take_at(&[63; 32], start + Duration::from_secs(1)));
        for byte in 0..63 {
            assert!(copies.take_at(&[byte; 32], start + Duration::from_secs(1)));
        }
        // Once the others have aged out the newcomer is remembered.
        copies.note_at([200; 32], start + Duration::from_secs(4));
        assert!(copies.take_at(&[200; 32], start + Duration::from_secs(4)));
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
