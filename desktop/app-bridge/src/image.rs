//! PNG cropping for element screenshots.
//!
//! A capture always covers a whole window; an element capture crops that bitmap
//! to the element's bounds. Bounds are reported in screen coordinates, so the
//! window origin is subtracted first, and DPI scaling is derived from the ratio
//! between the decoded image size and the window's reported size (a scaled
//! display returns a bitmap larger than the logical bounds).

use std::io::Cursor;

use crate::protocol::{error_kind, Bounds, ErrorInfo};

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
}
