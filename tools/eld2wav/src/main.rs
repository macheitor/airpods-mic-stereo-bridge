//! Decodes a capture written by airpods_spike.py (records of `stamp u32 LE, len u8, AAC-ELD unit`)
//! into a 64 kHz mono 16-bit WAV, the way Pods does: each unit is 480 samples played at 64 kHz.
use std::{env, fs, io::Write};

const RATE: u32 = 64_000;

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() != 3 {
        eprintln!("usage: eld2wav <capture.eld> <out.wav>");
        std::process::exit(2);
    }
    let data = fs::read(&args[1]).expect("read capture");
    let mut dec = pods_aac::Decoder::with_config(&pods_aac::EXPECTED_CONFIG).expect("decoder");
    let mut pcm: Vec<i16> = Vec::new();
    let (mut i, mut units, mut errors, mut gaps) = (0usize, 0u32, 0u32, 0u32);
    let mut last: Option<u32> = None;
    while i + 5 <= data.len() {
        let stamp = u32::from_le_bytes(data[i..i + 4].try_into().unwrap());
        let len = data[i + 4] as usize;
        i += 5;
        if i + len > data.len() {
            break;
        }
        let unit = &data[i..i + len];
        i += len;
        if let Some(prev) = last {
            let step = stamp.wrapping_sub(prev);
            if step != 180 {
                gaps += 1;
                // Fill a short gap with silence so timing stays honest.
                let missing = (step / 180).saturating_sub(1).min(8) as usize;
                pcm.extend(std::iter::repeat_n(0i16, missing * 480));
            }
        }
        last = Some(stamp);
        units += 1;
        match dec.decode(unit) {
            Ok(samples) => pcm.extend(samples.iter().map(|s| (s.clamp(-1.0, 1.0) * 32767.0) as i16)),
            Err(_) => {
                errors += 1;
                pcm.extend(std::iter::repeat_n(0i16, 480));
            }
        }
    }
    let mut out = fs::File::create(&args[2]).expect("create wav");
    let bytes = (pcm.len() * 2) as u32;
    let mut h = Vec::with_capacity(44);
    h.extend(b"RIFF");
    h.extend((36 + bytes).to_le_bytes());
    h.extend(b"WAVEfmt ");
    h.extend(16u32.to_le_bytes());
    h.extend(1u16.to_le_bytes());
    h.extend(1u16.to_le_bytes());
    h.extend(RATE.to_le_bytes());
    h.extend((RATE * 2).to_le_bytes());
    h.extend(2u16.to_le_bytes());
    h.extend(16u16.to_le_bytes());
    h.extend(b"data");
    h.extend(bytes.to_le_bytes());
    out.write_all(&h).unwrap();
    for s in &pcm {
        out.write_all(&s.to_le_bytes()).unwrap();
    }
    eprintln!(
        "units={units} decode_errors={errors} stamp_gaps={gaps} duration={:.2}s",
        pcm.len() as f64 / RATE as f64
    );
}
