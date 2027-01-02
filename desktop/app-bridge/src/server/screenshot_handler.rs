use std::sync::Arc;

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use serde_json::json;

use crate::protocol::{
    error_kind, Bounds, Envelope, ErrorInfo, Health, ScreenshotMetadata, ScreenshotRequest,
};
use crate::Backend;

use super::{
    bad_request, bounds_signature, decode_json, lock_unpoisoned, CallResult, Response, ServerState,
};

const SCREEN_WIDTH_HEADER: &str = "X-Screen-Width";
const SCREEN_HEIGHT_HEADER: &str = "X-Screen-Height";
const SCREEN_ORIGIN_X_HEADER: &str = "X-Screen-Origin-X";
const SCREEN_ORIGIN_Y_HEADER: &str = "X-Screen-Origin-Y";
const SCREEN_SCALE_HEADER: &str = "X-Screen-Scale";

impl ServerState {
    pub(super) fn screenshot_response(&self, body: &[u8]) -> Response {
        let request: ScreenshotRequest = match decode_json(body) {
            Ok(request) => request,
            Err(message) => return bad_request("screenshot", message),
        };

        if request.full_screen && request.target.is_some() {
            return bad_request(
                "screenshot",
                "full_screen and target are mutually exclusive".to_string(),
            );
        }

        if !request.full_screen && request.window.trim().is_empty() {
            return bad_request(
                "screenshot",
                "screenshot needs a window, a target, or full_screen".to_string(),
            );
        }

        let mut request = request;
        let mut variant = "full".to_string();
        let mut crop = None;
        let include_metadata = request.include_metadata;
        let want_jpeg = request
            .format
            .as_deref()
            .is_some_and(|fmt| fmt.eq_ignore_ascii_case("jpeg") || fmt.eq_ignore_ascii_case("jpg"));
        let max_side = request.max_side;
        let jpeg_quality = request.quality.unwrap_or(85);
        let crop_rect = request.crop;

        if request.full_screen {
            request.window.clear();
            request.target = None;
        } else if let Some(target) = request.target.clone().filter(|target| !target.is_empty()) {
            match self.resolve_screenshot_target(&request.window, &target) {
                Ok(resolved) => {
                    variant = format!(
                        "element:{}:{}",
                        resolved.element.id.unwrap_or_default(),
                        bounds_signature(&resolved.element_bounds)
                    );
                    crop = Some((resolved.window_bounds, resolved.element_bounds));
                    request.window = resolved.window_handle;
                    request.target = Some(resolved.element);
                }
                Err(error) => {
                    return Response::json(
                        200,
                        Envelope::fail("screenshot", error, self.live_health()),
                    )
                }
            }
        }

        let key = if include_metadata || want_jpeg || crop_rect.is_some() {
            None
        } else {
            self.screenshot_key(&request.window, &variant)
        };

        if let Some((window, bounds)) = key.as_ref() {
            if let Some((bytes, burst)) =
                lock_unpoisoned(&self.screenshot_cache).cached(window, *bounds)
            {
                let note = format!("screenshot served from cache for '{window}' (burst {burst})");

                return Response::png_with_note(bytes, note);
            }
        }

        let backend = Arc::clone(&self.backend);
        let capture = request.clone();
        let direct_jpeg = want_jpeg && crop.is_none();
        let call = move || {
            capture_image(
                backend.as_ref(),
                &capture,
                direct_jpeg,
                crop_rect,
                max_side,
                jpeg_quality,
                include_metadata,
            )
        };

        match self.call_serialized(call) {
            CallResult::Done((bytes, metadata)) => {
                let bytes = match crop_image(bytes, crop) {
                    Ok(cropped) => cropped,
                    Err(error) => {
                        return Response::json(
                            200,
                            Envelope::fail("screenshot", error, Health::Degraded),
                        )
                    }
                };

                if want_jpeg {
                    let jpeg_bytes = if crop.is_some() {
                        match crate::image::transcode_png_to_jpeg(&bytes, max_side, jpeg_quality) {
                            Ok(encoded) => encoded,
                            Err(error) => {
                                return Response::json(
                                    200,
                                    Envelope::fail("screenshot", error, Health::Degraded),
                                )
                            }
                        }
                    } else {
                        bytes
                    };
                    let headers = metadata.as_ref().map(metadata_headers).unwrap_or_default();

                    return Response::jpeg(jpeg_bytes, headers);
                }

                if let Some(metadata) = metadata {
                    return Response::json(
                        200,
                        Envelope::ok(
                            "screenshot",
                            json!({
                                "png_base64": STANDARD.encode(&bytes),
                                "metadata": metadata,
                            }),
                            self.live_health(),
                        ),
                    );
                }

                if let Some((window, bounds)) = key {
                    lock_unpoisoned(&self.screenshot_cache).store(&window, bounds, bytes.clone());
                }

                Response::png(bytes)
            }
            CallResult::TimedOut => Response::json(
                200,
                Envelope::fail(
                    "screenshot",
                    ErrorInfo::new(error_kind::TIMEOUT, "screenshot timed out"),
                    Health::Degraded,
                ),
            ),
            CallResult::Failed(error) => {
                Response::json(200, Envelope::fail("screenshot", error, Health::Degraded))
            }
        }
    }
}

fn capture_image(
    backend: &dyn Backend,
    capture: &ScreenshotRequest,
    direct_jpeg: bool,
    crop_rect: Option<[i32; 4]>,
    max_side: Option<u32>,
    jpeg_quality: u8,
    include_metadata: bool,
) -> Result<(Vec<u8>, Option<ScreenshotMetadata>), ErrorInfo> {
    if direct_jpeg {
        if crop_rect.is_none() {
            if let Some(result) = backend.screenshot_jpeg(capture, max_side, jpeg_quality) {
                let bytes = result?;
                let metadata = if include_metadata {
                    Some(build_metadata(backend, capture, None)?)
                } else {
                    None
                };
                return Ok((bytes, metadata));
            }
        }
        let mut crop_meta: Option<(u32, u32, i32, i32)> = None;
        let bytes = match (backend.screenshot_rgba(capture), crop_rect) {
            (Some(Ok((width, height, rgba))), Some(rect)) => {
                let (cw, ch, cl, ct, cropped) =
                    crate::image::crop_rgba(width, height, &rgba, rect)?;
                crop_meta = Some((cw, ch, cl, ct));
                crate::image::encode_jpeg_from_rgba(cw, ch, &cropped, max_side, jpeg_quality)?
            }
            (Some(Ok((width, height, rgba))), None) => {
                crate::image::encode_jpeg_from_rgba(width, height, &rgba, max_side, jpeg_quality)?
            }
            (Some(Err(error)), _) => return Err(error),
            (None, Some(rect)) => {
                let png_bytes = backend.screenshot(capture)?;
                let (cw, ch, cl, ct, jpeg) = crate::image::crop_and_encode_png_to_jpeg(
                    &png_bytes,
                    rect,
                    max_side,
                    jpeg_quality,
                )?;
                crop_meta = Some((cw, ch, cl, ct));
                jpeg
            }
            (None, None) => {
                let png_bytes = backend.screenshot(capture)?;
                crate::image::transcode_png_to_jpeg(&png_bytes, max_side, jpeg_quality)?
            }
        };
        let metadata = if include_metadata {
            Some(build_metadata(backend, capture, crop_meta)?)
        } else {
            None
        };
        return Ok((bytes, metadata));
    }

    let bytes = backend.screenshot(capture)?;
    let metadata = if include_metadata {
        Some(build_metadata(backend, capture, None)?)
    } else {
        None
    };
    Ok((bytes, metadata))
}

fn crop_image(bytes: Vec<u8>, crop: Option<(Bounds, Bounds)>) -> Result<Vec<u8>, ErrorInfo> {
    match crop {
        Some((window_bounds, element_bounds)) => {
            crate::image::crop_png_to_bounds(&bytes, &window_bounds, &element_bounds)
        }
        None => Ok(bytes),
    }
}

fn build_metadata(
    backend: &dyn Backend,
    capture: &ScreenshotRequest,
    crop_meta: Option<(u32, u32, i32, i32)>,
) -> Result<ScreenshotMetadata, ErrorInfo> {
    let mut meta = backend.screenshot_metadata(capture)?;

    if let Some((cw, ch, cl, ct)) = crop_meta {
        meta.origin_x += cl;
        meta.origin_y += ct;
        meta.width = cw;
        meta.height = ch;
        meta.scale = 1.0;
    }

    Ok(meta)
}

fn metadata_headers(metadata: &ScreenshotMetadata) -> Vec<(String, String)> {
    vec![
        (SCREEN_WIDTH_HEADER.to_string(), metadata.width.to_string()),
        (
            SCREEN_HEIGHT_HEADER.to_string(),
            metadata.height.to_string(),
        ),
        (
            SCREEN_ORIGIN_X_HEADER.to_string(),
            metadata.origin_x.to_string(),
        ),
        (
            SCREEN_ORIGIN_Y_HEADER.to_string(),
            metadata.origin_y.to_string(),
        ),
        (SCREEN_SCALE_HEADER.to_string(), metadata.scale.to_string()),
    ]
}
