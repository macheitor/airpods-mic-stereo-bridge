//! Streaming decoder: reads `stamp u32 LE, len u8, AAC-ELD unit` records on stdin and writes
//! 64 kHz mono signed 16-bit little-endian PCM on stdout, flushing after every unit.
//! Short stamp gaps (up to 8 units) are filled with silence so timing stays steady.
use std::io::{self, Read, Write};

fn main() {
    let mut dec = pods_aac::Decoder::with_config(&pods_aac::EXPECTED_CONFIG).expect("decoder");
    let stdin = io::stdin();
    let mut input = stdin.lock();
    let stdout = io::stdout();
    let mut out = stdout.lock();
    let mut head = [0u8; 5];
    let mut unit = [0u8; 255];
    let mut last: Option<u32> = None;
    let silence = vec![0u8; 480 * 2];
    let mut pcm = Vec::with_capacity(480 * 2);
    loop {
        if input.read_exact(&mut head).is_err() {
            return;
        }
        let stamp = u32::from_le_bytes([head[0], head[1], head[2], head[3]]);
        let len = head[4] as usize;
        if input.read_exact(&mut unit[..len]).is_err() {
            return;
        }
        if let Some(prev) = last {
            let step = stamp.wrapping_sub(prev);
            if step != 180 {
                let missing = (step / 180).saturating_sub(1);
                if missing <= 8 {
                    for _ in 0..missing {
                        if out.write_all(&silence).is_err() {
                            return;
                        }
                    }
                }
            }
        }
        last = Some(stamp);
        pcm.clear();
        match dec.decode(&unit[..len]) {
            Ok(samples) => {
                for s in samples {
                    pcm.extend_from_slice(&((s.clamp(-1.0, 1.0) * 32767.0) as i16).to_le_bytes());
                }
            }
            Err(_) => pcm.extend_from_slice(&silence),
        }
        if out.write_all(&pcm).and_then(|_| out.flush()).is_err() {
            return;
        }
    }
}
