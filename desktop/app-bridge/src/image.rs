//! PNG cropping for element screenshots.
//!
//! A capture always covers a whole window; an element capture crops that bitmap
//! to the element's bounds. Bounds are reported in screen coordinates, so the
//! window origin is subtracted first, and DPI scaling is derived from the ratio
//! between the decoded image size and the window's reported size (a scaled
//! display returns a bitmap larger than the logical bounds).

use std::io::Cursor;

use crate::protocol::{error_kind, Bounds, ErrorInfo};

const RGBA_CHANNELS: usize = 4;
const MIN_JPEG_QUALITY: u8 = 1;
const MAX_JPEG_QUALITY: u8 = 100;

/// Crop the window PNG to `element_bounds` and return PNG bytes.
///
/// # Errors
///
/// `invalid_request` when the window or the resulting crop has no area, or the
/// element lies entirely outside the window; `backend_error` when the PNG
/// cannot be decoded or re-encoded.
pub fn crop_png_to_bounds(
    png_bytes: &[u8],
    window_bounds: &Bounds,
    element_bounds: &Bounds,
) -> Result<Vec<u8>, ErrorInfo> {
    if window_bounds.width <= 0 || window_bounds.height <= 0 {
        return Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            format!(
                "window has no capture area ({}x{})",
                window_bounds.width, window_bounds.height
            ),
        ));
    }

    let image = decode_rgba(png_bytes)?;
    let scale_x = image.width as f64 / f64::from(window_bounds.width);
    let scale_y = image.height as f64 / f64::from(window_bounds.height);

    let left = ((element_bounds.left - window_bounds.left) as f64 * scale_x).round() as i64;
    let top = ((element_bounds.top - window_bounds.top) as f64 * scale_y).round() as i64;
    let width = (f64::from(element_bounds.width.max(0)) * scale_x).round() as i64;
    let height = (f64::from(element_bounds.height.max(0)) * scale_y).round() as i64;

    let left = left.clamp(0, i64::from(image.width));
    let top = top.clamp(0, i64::from(image.height));
    let right = (left + width.max(1)).clamp(left, i64::from(image.width));
    let bottom = (top + height.max(1)).clamp(top, i64::from(image.height));

    let crop_width = right - left;
    let crop_height = bottom - top;

    if crop_width <= 0 || crop_height <= 0 {
        return Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            "the element crop has no area inside the captured window",
        ));
    }

    let (crop_width, crop_height) = (crop_width as u32, crop_height as u32);
    let mut cropped = Vec::with_capacity((crop_width * crop_height * 4) as usize);

    for y in top as u32..bottom as u32 {
        let start = ((y * image.width + left as u32) * 4) as usize;
        let end = start + (crop_width * 4) as usize;
        cropped.extend_from_slice(&image.pixels[start..end]);
    }

    encode_rgba(crop_width, crop_height, &cropped)
}

struct RgbaImage {
    width: u32,
    height: u32,
    pixels: Vec<u8>,
}

fn decode_rgba(png_bytes: &[u8]) -> Result<RgbaImage, ErrorInfo> {
    let mut decoder = png::Decoder::new(Cursor::new(png_bytes));
    decoder.set_transformations(png::Transformations::EXPAND);
    let mut reader = decoder.read_info().map_err(decode_error)?;
    let buffer_size = reader.output_buffer_size().ok_or_else(|| {
        ErrorInfo::new(error_kind::BACKEND_ERROR, "the PNG reports no pixel data")
    })?;
    let mut buffer = vec![0u8; buffer_size];
    let info = reader.next_frame(&mut buffer).map_err(decode_error)?;
    let (width, height) = (info.width, info.height);
    let channels = match info.color_type {
        png::ColorType::Rgba => 4,
        png::ColorType::Rgb => 3,
        png::ColorType::GrayscaleAlpha => 2,
        png::ColorType::Grayscale => 1,
        png::ColorType::Indexed => {
            return Err(ErrorInfo::new(
                error_kind::BACKEND_ERROR,
                "indexed PNG captures are not supported",
            ))
        }
    };

    // EXPAND strips tRNS/indexing but keeps the channel count; normalize to RGBA
    // so the crop math has one stride.
    let mut pixels = Vec::with_capacity((width * height * 4) as usize);
    for chunk in buffer[..info.line_size * height as usize].chunks_exact(channels) {
        match channels {
            4 => pixels.extend_from_slice(chunk),
            3 => {
                pixels.extend_from_slice(chunk);
                pixels.push(255);
            }
            2 => {
                pixels.extend_from_slice(&[chunk[0], chunk[0], chunk[0], chunk[1]]);
            }
            _ => pixels.extend_from_slice(&[chunk[0], chunk[0], chunk[0], 255]),
        }
    }

    Ok(RgbaImage {
        width,
        height,
        pixels,
    })
}

fn encode_rgba(width: u32, height: u32, pixels: &[u8]) -> Result<Vec<u8>, ErrorInfo> {
    let mut output = Vec::new();
    {
        let mut encoder = png::Encoder::new(&mut output, width, height);
        encoder.set_color(png::ColorType::Rgba);
        encoder.set_depth(png::BitDepth::Eight);
        let mut writer = encoder.write_header().map_err(encode_error)?;
        writer.write_image_data(pixels).map_err(encode_error)?;
    }

    Ok(output)
}

/// Encode raw RGBA pixels as JPEG bytes, optionally downscaling so the
/// longest side is at most `max_side`.
pub fn encode_jpeg_from_rgba(
    width: u32,
    height: u32,
    rgba: &[u8],
    max_side: Option<u32>,
    quality: u8,
) -> Result<Vec<u8>, ErrorInfo> {
    if width == 0 || height == 0 {
        return Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            "cannot encode an empty image as JPEG",
        ));
    }

    validate_rgba_buffer(width, height, rgba)?;

    let (out_w, out_h, rgb) = downscale_rgba_to_rgb(width, height, rgba, max_side);
    let clamped_quality = quality.clamp(MIN_JPEG_QUALITY, MAX_JPEG_QUALITY);
    let mut output = Vec::with_capacity((out_w as usize * out_h as usize) / 6);
    encode_rgb_jpeg(&rgb, out_w, out_h, clamped_quality, &mut output)?;

    Ok(output)
}

/// Encode top-down 32-bit BGRA/BGRX pixels directly as JPEG bytes, fusing the
/// B/R channel swap and optional downscale into one pass (no intermediate RGBA copy).
pub fn encode_jpeg_from_bgra(
    width: u32,
    height: u32,
    bgra: &[u8],
    max_side: Option<u32>,
    quality: u8,
) -> Result<Vec<u8>, ErrorInfo> {
    if width == 0 || height == 0 {
        return Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            "cannot encode an empty image as JPEG",
        ));
    }

    validate_rgba_buffer(width, height, bgra)?;

    let (out_w, out_h, rgb) = downscale_bgra_to_rgb(width, height, bgra, max_side);
    let clamped_quality = quality.clamp(MIN_JPEG_QUALITY, MAX_JPEG_QUALITY);
    let mut output = Vec::with_capacity((out_w as usize * out_h as usize) / 6);
    encode_rgb_jpeg(&rgb, out_w, out_h, clamped_quality, &mut output)?;

    Ok(output)
}

fn encode_rgb_jpeg(
    rgb: &[u8],
    width: u32,
    height: u32,
    quality: u8,
    output: &mut Vec<u8>,
) -> Result<(), ErrorInfo> {
    let encoder = jpeg_encoder::Encoder::new(output, quality);
    encoder
        .encode(
            rgb,
            width as u16,
            height as u16,
            jpeg_encoder::ColorType::Rgb,
        )
        .map_err(|error| {
            ErrorInfo::new(
                error_kind::BACKEND_ERROR,
                format!("could not encode screenshot as JPEG: {error}"),
            )
        })
}

/// Decode PNG bytes and re-encode them as JPEG, optionally downscaling so the
/// longest side is at most `max_side`.
pub fn transcode_png_to_jpeg(
    png_bytes: &[u8],
    max_side: Option<u32>,
    quality: u8,
) -> Result<Vec<u8>, ErrorInfo> {
    let image = decode_rgba(png_bytes)?;
    encode_jpeg_from_rgba(image.width, image.height, &image.pixels, max_side, quality)
}

/// Crop an RGBA buffer to `[left, top, right, bottom]`, clamping to image bounds.
///
/// Returns `(crop_width, crop_height, clamped_left, clamped_top, cropped_rgba)`.
pub fn crop_rgba(
    width: u32,
    height: u32,
    rgba: &[u8],
    rect: [i32; 4],
) -> Result<(u32, u32, i32, i32, Vec<u8>), ErrorInfo> {
    validate_rgba_buffer(width, height, rgba)?;

    let img_w = width as i32;
    let img_h = height as i32;
    let left = rect[0].clamp(0, img_w);
    let top = rect[1].clamp(0, img_h);
    let right = rect[2].clamp(0, img_w);
    let bottom = rect[3].clamp(0, img_h);

    if right <= left || bottom <= top {
        return Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            format!("crop rect {rect:?} is empty within {width}x{height}"),
        ));
    }

    let crop_w = (right - left) as u32;
    let crop_h = (bottom - top) as u32;
    let src_stride = (width as usize) * 4;
    let row_bytes = (crop_w as usize) * 4;
    let mut out = Vec::with_capacity(row_bytes * (crop_h as usize));

    for row in top..bottom {
        let start = (row as usize) * src_stride + (left as usize) * 4;
        out.extend_from_slice(&rgba[start..start + row_bytes]);
    }

    Ok((crop_w, crop_h, left, top, out))
}

/// Decode PNG bytes, crop to `[left, top, right, bottom]`, and encode as JPEG.
pub fn crop_and_encode_png_to_jpeg(
    png_bytes: &[u8],
    rect: [i32; 4],
    max_side: Option<u32>,
    quality: u8,
) -> Result<(u32, u32, i32, i32, Vec<u8>), ErrorInfo> {
    let image = decode_rgba(png_bytes)?;
    let (cw, ch, cl, ct, cropped) = crop_rgba(image.width, image.height, &image.pixels, rect)?;
    let jpeg = encode_jpeg_from_rgba(cw, ch, &cropped, max_side, quality)?;
    Ok((cw, ch, cl, ct, jpeg))
}
fn validate_rgba_buffer(width: u32, height: u32, rgba: &[u8]) -> Result<(), ErrorInfo> {
    let expected = (width as usize)
        .checked_mul(height as usize)
        .and_then(|pixels| pixels.checked_mul(RGBA_CHANNELS))
        .ok_or_else(|| ErrorInfo::new(error_kind::INVALID_REQUEST, "image dimensions overflow"))?;

    if rgba.len() != expected {
        return Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            format!("RGBA buffer has {} bytes, expected {expected}", rgba.len()),
        ));
    }

    Ok(())
}

fn downscale_rgba_to_rgb(
    width: u32,
    height: u32,
    rgba: &[u8],
    max_side: Option<u32>,
) -> (u32, u32, Vec<u8>) {
    let longest = width.max(height);
    let target_max = max_side.unwrap_or(0);

    if target_max == 0 || longest <= target_max {
        let mut rgb = Vec::with_capacity((width as usize) * (height as usize) * 3);

        for chunk in rgba.chunks_exact(4) {
            rgb.push(chunk[0]);
            rgb.push(chunk[1]);
            rgb.push(chunk[2]);
        }

        return (width, height, rgb);
    }

    let scale = f64::from(target_max) / f64::from(longest);
    let out_w = ((f64::from(width) * scale).round() as u32).max(1);
    let out_h = ((f64::from(height) * scale).round() as u32).max(1);
    let mut rgb = Vec::with_capacity((out_w as usize) * (out_h as usize) * 3);

    for dy in 0..out_h {
        let sy = (u64::from(dy) * u64::from(height) / u64::from(out_h)) as usize;
        let row_offset = sy * (width as usize) * 4;

        for dx in 0..out_w {
            let sx = (u64::from(dx) * u64::from(width) / u64::from(out_w)) as usize;
            let idx = row_offset + sx * 4;
            rgb.push(rgba[idx]);
            rgb.push(rgba[idx + 1]);
            rgb.push(rgba[idx + 2]);
        }
    }

    (out_w, out_h, rgb)
}

fn downscale_bgra_to_rgb(
    width: u32,
    height: u32,
    bgra: &[u8],
    max_side: Option<u32>,
) -> (u32, u32, Vec<u8>) {
    let longest = width.max(height);
    let target_max = max_side.unwrap_or(0);

    if target_max == 0 || longest <= target_max {
        let mut rgb = Vec::with_capacity((width as usize) * (height as usize) * 3);

        for chunk in bgra.chunks_exact(4) {
            rgb.push(chunk[2]);
            rgb.push(chunk[1]);
            rgb.push(chunk[0]);
        }

        return (width, height, rgb);
    }

    let scale = f64::from(target_max) / f64::from(longest);
    let out_w = ((f64::from(width) * scale).round() as u32).max(1);
    let out_h = ((f64::from(height) * scale).round() as u32).max(1);
    let mut rgb = Vec::with_capacity((out_w as usize) * (out_h as usize) * 3);
    let x_offsets: Vec<usize> = (0..out_w)
        .map(|dx| ((u64::from(dx) * u64::from(width) / u64::from(out_w)) as usize) * 4)
        .collect();
    let stride = (width as usize) * 4;

    for dy in 0..out_h {
        let sy = (u64::from(dy) * u64::from(height) / u64::from(out_h)) as usize;
        let row = &bgra[sy * stride..];

        for &x_off in &x_offsets {
            rgb.push(row[x_off + 2]);
            rgb.push(row[x_off + 1]);
            rgb.push(row[x_off]);
        }
    }

    (out_w, out_h, rgb)
}
fn decode_error(error: png::DecodingError) -> ErrorInfo {
    ErrorInfo::new(
        error_kind::BACKEND_ERROR,
        format!("could not decode the captured PNG: {error}"),
    )
}

fn encode_error(error: png::EncodingError) -> ErrorInfo {
    ErrorInfo::new(
        error_kind::BACKEND_ERROR,
        format!("could not encode the cropped PNG: {error}"),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn solid_png(width: u32, height: u32) -> Vec<u8> {
        let pixels: Vec<u8> = (0..width * height)
            .flat_map(|index| {
                let shade = (index % 256) as u8;
                [shade, shade, shade, 255]
            })
            .collect();
        encode_rgba(width, height, &pixels).unwrap()
    }

    fn decode(png_bytes: &[u8]) -> RgbaImage {
        decode_rgba(png_bytes).unwrap()
    }

    fn window() -> Bounds {
        Bounds {
            left: 100,
            top: 200,
            width: 400,
            height: 300,
        }
    }

    #[test]
    fn crops_element_relative_to_window_origin() {
        let png = solid_png(400, 300);
        let element = Bounds {
            left: 150,
            top: 250,
            width: 100,
            height: 50,
        };

        let cropped = crop_png_to_bounds(&png, &window(), &element).unwrap();
        let image = decode(&cropped);

        assert_eq!((image.width, image.height), (100, 50));
        let first = &image.pixels[..4];
        let expected = (50 * 400 + 50) as u8;
        assert_eq!(first, &[expected, expected, expected, 255]);
    }

    #[test]
    fn scales_crop_for_high_dpi_captures() {
        let png = solid_png(800, 600);
        let element = Bounds {
            left: 300,
            top: 400,
            width: 100,
            height: 100,
        };

        let cropped = crop_png_to_bounds(&png, &window(), &element).unwrap();
        let image = decode(&cropped);

        assert_eq!((image.width, image.height), (200, 200));
    }

    #[test]
    fn clamps_crop_to_image_bounds() {
        let png = solid_png(400, 300);
        let element = Bounds {
            left: 450,
            top: 250,
            width: 100,
            height: 100,
        };

        let cropped = crop_png_to_bounds(&png, &window(), &element).unwrap();
        assert_eq!(decode(&cropped).width, 50);
    }

    #[test]
    fn rejects_element_outside_the_window() {
        let png = solid_png(400, 300);
        let element = Bounds {
            left: 600,
            top: 200,
            width: 10,
            height: 10,
        };

        let error = crop_png_to_bounds(&png, &window(), &element).unwrap_err();
        assert_eq!(error.kind, error_kind::INVALID_REQUEST);
    }

    #[test]
    fn rejects_zero_area_window() {
        let png = solid_png(10, 10);
        let error = crop_png_to_bounds(
            &png,
            &Bounds::default(),
            &Bounds {
                width: 1,
                height: 1,
                ..Bounds::default()
            },
        )
        .unwrap_err();

        assert_eq!(error.kind, error_kind::INVALID_REQUEST);
    }

    #[test]
    fn rejects_undecodable_bytes() {
        let error = crop_png_to_bounds(
            b"not a png",
            &window(),
            &Bounds {
                width: 10,
                height: 10,
                ..Bounds::default()
            },
        )
        .unwrap_err();

        assert_eq!(error.kind, error_kind::BACKEND_ERROR);
    }

    #[test]
    fn encodes_and_downscales_jpeg_from_rgba_and_png() {
        let pixels = vec![120u8; 400 * 200 * 4];
        let jpeg = encode_jpeg_from_rgba(400, 200, &pixels, Some(200), 85).unwrap();
        assert!(jpeg.starts_with(&[0xff, 0xd8, 0xff]));

        let png = solid_png(300, 150);
        let transcoded = transcode_png_to_jpeg(&png, None, 80).unwrap();
        assert!(transcoded.starts_with(&[0xff, 0xd8, 0xff]));
    }

    #[test]
    fn crops_rgba_and_clamps_bounds() {
        let width = 10u32;
        let height = 8u32;
        let mut pixels = Vec::with_capacity((width * height * 4) as usize);

        for y in 0..height {
            for x in 0..width {
                pixels.extend_from_slice(&[x as u8, y as u8, 0, 255]);
            }
        }

        let (cw, ch, cl, ct, cropped) = crop_rgba(width, height, &pixels, [3, 2, 12, 6]).unwrap();
        assert_eq!((cw, ch, cl, ct), (7, 4, 3, 2));
        assert_eq!(&cropped[..4], &[3, 2, 0, 255]);

        let err = crop_rgba(width, height, &pixels, [10, 0, 12, 4]).unwrap_err();
        assert_eq!(err.kind, error_kind::INVALID_REQUEST);
    }
}
