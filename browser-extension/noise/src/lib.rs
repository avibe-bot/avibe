use snow::{Builder, HandshakeState, TransportState};
use wasm_bindgen::prelude::*;

const PROTOCOL: &str = "Noise_NK_25519_AESGCM_SHA256";
const PROLOGUE: &[u8] = b"avibe.browser.v2";
const MAX_MESSAGE: usize = 65_535;
const TAG: usize = 16;

#[wasm_bindgen]
pub struct Handshake(Option<HandshakeState>);

#[wasm_bindgen]
impl Handshake {
    pub fn initiator(remote_key: &[u8]) -> Result<Handshake, String> {
        if remote_key.len() != 32 {
            return Err("Invalid instance key length".into());
        }
        let state = Builder::new(PROTOCOL.parse().map_err(noise_error)?)
            .prologue(PROLOGUE)
            .map_err(noise_error)?
            .remote_public_key(remote_key)
            .map_err(noise_error)?
            .build_initiator()
            .map_err(noise_error)?;
        Ok(Self(Some(state)))
    }

    pub fn write(&mut self) -> Result<Vec<u8>, String> {
        let mut out = vec![0; 48];
        let length = self
            .state()?
            .write_message(&[], &mut out)
            .map_err(noise_error)?;
        out.truncate(length);
        Ok(out)
    }

    pub fn read(&mut self, message: &[u8]) -> Result<(), String> {
        if message.len() != 48 {
            return Err("Invalid handshake length".into());
        }
        let n = self
            .state()?
            .read_message(message, &mut [])
            .map_err(noise_error)?;
        if n != 0 {
            return Err("Unexpected handshake payload".into());
        }
        Ok(())
    }

    pub fn finish(&mut self) -> Result<Transport, String> {
        let handshake = self.0.take().ok_or("Handshake already consumed")?;
        Ok(Transport(
            handshake.into_transport_mode().map_err(noise_error)?,
        ))
    }

    fn state(&mut self) -> Result<&mut HandshakeState, String> {
        self.0
            .as_mut()
            .ok_or_else(|| "Handshake already consumed".into())
    }
}

#[wasm_bindgen]
pub struct Transport(TransportState);

#[wasm_bindgen]
impl Transport {
    pub fn seal(&mut self, message: &[u8]) -> Result<Vec<u8>, String> {
        if message.len() > MAX_MESSAGE - TAG {
            return Err("Noise message too large".into());
        }
        let mut out = vec![0; message.len() + TAG];
        let length = self
            .0
            .write_message(message, &mut out)
            .map_err(noise_error)?;
        out.truncate(length);
        Ok(out)
    }

    pub fn open(&mut self, message: &[u8]) -> Result<Vec<u8>, String> {
        if !(TAG..=MAX_MESSAGE).contains(&message.len()) {
            return Err("Invalid Noise message length".into());
        }
        let mut out = vec![0; message.len() - TAG];
        let length = self
            .0
            .read_message(message, &mut out)
            .map_err(noise_error)?;
        out.truncate(length);
        Ok(out)
    }
}

fn noise_error(err: snow::Error) -> String {
    err.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    fn bytes(value: &Value) -> Vec<u8> {
        let hex = value.as_str().unwrap();
        (0..hex.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
            .collect()
    }

    fn match_vector(raw: &str, product_vector: bool) {
        let vector: Value = serde_json::from_str(raw).unwrap();
        let mut initiator = Builder::new(PROTOCOL.parse().unwrap())
            .prologue(&bytes(&vector["init_prologue"]))
            .unwrap()
            .remote_public_key(&bytes(&vector["init_remote_static"]))
            .unwrap()
            .fixed_ephemeral_key_for_testing_only(&bytes(&vector["init_ephemeral"]))
            .build_initiator()
            .unwrap();
        let mut responder = Builder::new(PROTOCOL.parse().unwrap())
            .prologue(&bytes(&vector["resp_prologue"]))
            .unwrap()
            .local_private_key(&bytes(&vector["resp_static"]))
            .unwrap()
            .fixed_ephemeral_key_for_testing_only(&bytes(&vector["resp_ephemeral"]))
            .build_responder()
            .unwrap();
        let messages = vector["messages"].as_array().unwrap();
        let mut cipher = [0; 128];
        let mut plaintext = [0; 128];
        for (index, message) in messages[..2].iter().enumerate() {
            let (sender, receiver) = if index == 0 {
                (&mut initiator, &mut responder)
            } else {
                (&mut responder, &mut initiator)
            };
            let payload = bytes(&message["payload"]);
            let size = sender.write_message(&payload, &mut cipher).unwrap();
            assert_eq!(&cipher[..size], bytes(&message["ciphertext"]));
            let size = receiver
                .read_message(&cipher[..size], &mut plaintext)
                .unwrap();
            assert_eq!(&plaintext[..size], payload);
        }
        assert_eq!(
            initiator.get_handshake_hash(),
            bytes(&vector["handshake_hash"])
        );
        assert_eq!(
            responder.get_handshake_hash(),
            bytes(&vector["handshake_hash"])
        );
        if product_vector {
            assert_eq!(bytes(&vector["init_prologue"]), PROLOGUE);
            assert_eq!(bytes(&vector["resp_prologue"]), PROLOGUE);
        }
        let mut initiator = Transport(initiator.into_transport_mode().unwrap());
        let mut responder = Transport(responder.into_transport_mode().unwrap());
        for (index, message) in messages[2..].iter().enumerate() {
            let (sender, receiver) = if index % 2 == 0 {
                (&mut initiator, &mut responder)
            } else {
                (&mut responder, &mut initiator)
            };
            let payload = bytes(&message["payload"]);
            let packet = sender.seal(&payload).unwrap();
            assert_eq!(packet, bytes(&message["ciphertext"]));
            assert_eq!(receiver.open(&packet).unwrap(), payload);
        }
    }

    #[test]
    fn matches_browser_channel_noise_vectors() {
        match_vector(
            include_str!("../../../tests/fixtures/browser_noise/avibe-v2.json"),
            true,
        );
        match_vector(
            include_str!("../../../tests/fixtures/browser_noise/cacophony-nk.json"),
            false,
        );
    }
}
