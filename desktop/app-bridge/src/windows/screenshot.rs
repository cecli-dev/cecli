//! Windows window capture owned by T9.
//!
//! `capture` is wired from [`super::WindowsBackend::screenshot`]. It renders a
//! window with `PrintWindow`/`PW_RENDERFULLCONTENT` into a top-down 32-bit DIB
//! and falls back to `BitBlt` from the window DC. Pixel conversion and PNG
//! encoding are platform-independent; only the Win32 module is gated.

use crate::protocol::{error_kind, ErrorInfo, ScreenshotMetadata, WindowInfo};

/// Capture one visible window as PNG bytes.
///
/// # Errors
///
/// `target_not_found` when the handle is invalid, closed, or reused;
/// `capture_excluded` for cloaked or capture-protected windows, and when both
/// capture paths return an empty frame; `backend_error` for GDI failures;
/// `invalid_request` when the window has no usable size.
#[cfg(windows)]
pub fn capture(window: &WindowInfo) -> Result<Vec<u8>, ErrorInfo> {
    let (width, height, rgba) = win32::capture_rgba(window)?;
    encode_png(width, height, &rgba)
}

/// Capture the whole virtual desktop as PNG bytes.
///
/// # Errors
///
/// `backend_error` when the virtual screen has no area or GDI fails.
#[cfg(windows)]
pub fn capture_full_screen() -> Result<Vec<u8>, ErrorInfo> {
    let (width, height, rgba) = win32::capture_full_rgba()?;
    encode_png(width, height, &rgba)
}

/// Capture the whole virtual desktop as raw RGBA pixels.
#[cfg(windows)]
pub fn capture_full_screen_rgba() -> Result<(u32, u32, Vec<u8>), ErrorInfo> {
    win32::capture_full_rgba()
}

/// Capture the whole virtual desktop directly to JPEG without an intermediate RGBA copy.
#[cfg(windows)]
pub fn capture_full_screen_jpeg(
    max_side: Option<u32>,
    quality: u8,
) -> Result<Vec<u8>, ErrorInfo> {
    win32::capture_full_jpeg(max_side, quality)
}


/// Capture one visible window as raw RGBA pixels.
#[cfg(windows)]
pub fn capture_window_rgba(window: &WindowInfo) -> Result<(u32, u32, Vec<u8>), ErrorInfo> {
    win32::capture_rgba(window)
}

/// Coordinate metadata for the current virtual desktop capture.
#[cfg(windows)]
pub fn capture_full_screen_metadata() -> Result<ScreenshotMetadata, ErrorInfo> {
    let (origin_x, origin_y, width, height) = win32::full_screen_metrics()?;

    Ok(ScreenshotMetadata {
        origin_x,
        origin_y,
        width,
        height,
        scale: 1.0,
    })
}

/// Encode tightly packed RGBA pixels as PNG bytes.
pub(crate) fn encode_png(width: u32, height: u32, rgba: &[u8]) -> Result<Vec<u8>, ErrorInfo> {
    let expected = rgba_len(width, height)?;
    if rgba.len() != expected {
        return Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            format!("RGBA buffer has {} bytes, expected {expected}", rgba.len()),
        ));
    }

    let mut output = Vec::new();
    {
        let mut encoder = png::Encoder::new(&mut output, width, height);
        encoder.set_color(png::ColorType::Rgba);
        encoder.set_depth(png::BitDepth::Eight);
        let mut writer = encoder.write_header().map_err(|error| {
            ErrorInfo::new(
                error_kind::BACKEND_ERROR,
                format!("PNG header encoding failed: {error}"),
            )
        })?;
        writer.write_image_data(rgba).map_err(|error| {
            ErrorInfo::new(
                error_kind::BACKEND_ERROR,
                format!("PNG image encoding failed: {error}"),
            )
        })?;
    }

    Ok(output)
}

/// Convert a 32-bit BGRA/BGRX DIB into tightly packed RGBA with opaque alpha.
pub(crate) fn dib_to_rgba(
    width: u32,
    height: u32,
    dib: &[u8],
    top_down: bool,
) -> Result<Vec<u8>, ErrorInfo> {
    let expected = rgba_len(width, height)?;
    if dib.len() != expected {
        return Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            format!("DIB buffer has {} bytes, expected {expected}", dib.len()),
        ));
    }

    let width = width as usize;
    let height = height as usize;
    let stride = width * 4;
    let mut rgba = vec![0u8; expected];

    for y in 0..height {
        let source_row = if top_down { y } else { height - 1 - y };
        let source = &dib[source_row * stride..(source_row + 1) * stride];
        let destination = &mut rgba[y * stride..(y + 1) * stride];

        for (pixel, target) in source.chunks_exact(4).zip(destination.chunks_exact_mut(4)) {
            target[0] = pixel[2];
            target[1] = pixel[1];
            target[2] = pixel[0];
            target[3] = 255;
        }
    }

    Ok(rgba)
}

fn rgba_len(width: u32, height: u32) -> Result<usize, ErrorInfo> {
    if width == 0 || height == 0 {
        return Err(ErrorInfo::new(
            error_kind::INVALID_REQUEST,
            "image dimensions must be non-zero",
        ));
    }

    (width as usize)
        .checked_mul(height as usize)
        .and_then(|pixels| pixels.checked_mul(4))
        .ok_or_else(|| {
            ErrorInfo::new(
                error_kind::INVALID_REQUEST,
                "image dimensions are too large",
            )
        })
}

#[cfg(windows)]
mod win32 {
    use std::ffi::c_void;
    use std::mem::size_of;
    use std::ptr;

    use windows::Win32::Foundation::{GetLastError, HWND, RECT};
    use windows::Win32::Graphics::Dwm::{DwmGetWindowAttribute, DWMWA_CLOAKED};
    use windows::Win32::Graphics::Gdi::{
        BitBlt, CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GetDC, GetWindowDC,
        ReleaseDC, SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, CAPTUREBLT, DIB_RGB_COLORS,
        HBITMAP, HDC, HGDIOBJ, ROP_CODE, SRCCOPY,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        GetSystemMetrics, GetWindowDisplayAffinity, GetWindowRect, IsWindow, SM_CXVIRTUALSCREEN,
        SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, WDA_EXCLUDEFROMCAPTURE,
        WDA_MONITOR,
    };

    use super::{dib_to_rgba, ErrorInfo, WindowInfo};
    use crate::protocol::error_kind;
    use crate::windows::enumerate;

    const PW_RENDERFULLCONTENT: u32 = 0x2;

    #[link(name = "user32")]
    extern "system" {
        fn PrintWindow(hwnd: HWND, hdc_blt: HDC, flags: u32) -> i32;
    }

    /// Capture the window into tightly packed RGBA plus its dimensions.
    pub(super) fn capture_rgba(window: &WindowInfo) -> Result<(u32, u32, Vec<u8>), ErrorInfo> {
        let hwnd = resolve(window)?;
        reject_excluded(hwnd)?;
        let (width, height) = capture_size(hwnd, window)?;
        let dib = MemoryDib::create(width, height)?;
        render(hwnd, &dib, width, height)?;
        let rgba = dib_to_rgba(width as u32, height as u32, dib.bytes(), true)?;
        Ok((width as u32, height as u32, rgba))
    }

    /// Virtual desktop origin and dimensions in physical pixels.
    pub(super) fn full_screen_metrics() -> Result<(i32, i32, u32, u32), ErrorInfo> {
        let origin_x = unsafe { GetSystemMetrics(SM_XVIRTUALSCREEN) };
        let origin_y = unsafe { GetSystemMetrics(SM_YVIRTUALSCREEN) };
        let width = unsafe { GetSystemMetrics(SM_CXVIRTUALSCREEN) };
        let height = unsafe { GetSystemMetrics(SM_CYVIRTUALSCREEN) };

        if width <= 0 || height <= 0 {
            return Err(ErrorInfo::new(
                error_kind::INVALID_REQUEST,
                format!("the virtual screen has no area ({width}x{height})"),
            ));
        }

        Ok((origin_x, origin_y, width as u32, height as u32))
    }

    /// Capture the virtual desktop into tightly packed RGBA plus dimensions.
    pub(super) fn capture_full_rgba() -> Result<(u32, u32, Vec<u8>), ErrorInfo> {
        with_full_screen_bgra(|width, height, bgra| {
            let rgba = dib_to_rgba(width, height, bgra, true)?;
            Ok((width, height, rgba))
        })
    }

    /// Capture the virtual desktop directly from the cached BGRA DIB into JPEG bytes.
    pub(super) fn capture_full_jpeg(
        max_side: Option<u32>,
        quality: u8,
    ) -> Result<Vec<u8>, ErrorInfo> {
        with_full_screen_bgra(|width, height, bgra| {
            crate::image::encode_jpeg_from_bgra(width, height, bgra, max_side, quality)
        })
    }

    fn try_with_dxgi_full_screen_bgra<T>(
        expected_width: u32,
        expected_height: u32,
        f: &mut impl FnMut(u32, u32, &[u8]) -> Result<T, ErrorInfo>,
    ) -> Option<Result<T, ErrorInfo>> {
        use std::cell::RefCell;

        thread_local! {
            static DXGI_DUP: RefCell<Option<DxgiDuplicator>> = const { RefCell::new(None) };
        }

        DXGI_DUP.with(|cell| {
            let mut slot = cell.borrow_mut();

            if let Some(dup) = slot.as_ref() {
                if dup.width != expected_width || dup.height != expected_height {
                    *slot = None;
                }
            }

            if slot.is_none() {
                let dup = DxgiDuplicator::create(expected_width, expected_height)?;
                *slot = Some(dup);
            }

            let dup = slot.as_mut()?;

            match dup.capture_into_cache() {
                Ok(()) => Some(f(dup.width, dup.height, &dup.last_bgra)),
                Err(()) => {
                    *slot = None;
                    None
                }
            }
        })
    }

    struct DxgiDuplicator {
        device: windows::Win32::Graphics::Direct3D11::ID3D11Device,
        context: windows::Win32::Graphics::Direct3D11::ID3D11DeviceContext,
        duplication: windows::Win32::Graphics::Dxgi::IDXGIOutputDuplication,
        staging: windows::Win32::Graphics::Direct3D11::ID3D11Texture2D,
        width: u32,
        height: u32,
        has_frame: bool,
        last_bgra: Vec<u8>,
    }

    impl DxgiDuplicator {
        fn create(expected_width: u32, expected_height: u32) -> Option<Self> {
            use windows::core::Interface;
            use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_FEATURE_LEVEL_11_0};
            use windows::Win32::Graphics::Direct3D11::{
                D3D11CreateDevice, D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
            };
            use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};
            use windows::Win32::Graphics::Dxgi::{IDXGIDevice, IDXGIOutput1};

            unsafe {
                let mut device = None;
                let mut context = None;
                let feature_levels = [D3D_FEATURE_LEVEL_11_0];
                D3D11CreateDevice(
                    None,
                    D3D_DRIVER_TYPE_HARDWARE,
                    windows::Win32::Foundation::HMODULE::default(),
                    D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                    Some(&feature_levels),
                    D3D11_SDK_VERSION,
                    Some(&mut device),
                    None,
                    Some(&mut context),
                )
                .ok()?;

                let device = device?;
                let context = context?;
                let dxgi_device: IDXGIDevice = device.cast().ok()?;
                let adapter = dxgi_device.GetAdapter().ok()?;
                let output = adapter.EnumOutputs(0).ok()?;
                let desc = output.GetDesc().ok()?;
                let out_w = (desc.DesktopCoordinates.right - desc.DesktopCoordinates.left).max(0) as u32;
                let out_h = (desc.DesktopCoordinates.bottom - desc.DesktopCoordinates.top).max(0) as u32;

                if out_w != expected_width || out_h != expected_height || out_w == 0 || out_h == 0 {
                    return None;
                }

                let output1: IDXGIOutput1 = output.cast().ok()?;
                let duplication = output1.DuplicateOutput(&device).ok()?;

                let staging_desc = D3D11_TEXTURE2D_DESC {
                    Width: out_w,
                    Height: out_h,
                    MipLevels: 1,
                    ArraySize: 1,
                    Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                    SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
                    Usage: D3D11_USAGE_STAGING,
                    BindFlags: 0,
                    CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
                    MiscFlags: 0,
                };
                let mut staging = None;
                device.CreateTexture2D(&staging_desc, None, Some(&mut staging)).ok()?;
                let staging = staging?;

                Some(Self {
                    device,
                    context,
                    duplication,
                    staging,
                    width: out_w,
                    height: out_h,
                    has_frame: false,
                    last_bgra: vec![0u8; out_w as usize * out_h as usize * 4],
                })
            }
        }

        fn capture_into_cache(&mut self) -> Result<(), ()> {
            use windows::core::Interface;
            use windows::Win32::Graphics::Direct3D11::{
                ID3D11Texture2D, D3D11_MAPPED_SUBRESOURCE, D3D11_MAP_READ,
            };
            use windows::Win32::Graphics::Dxgi::{DXGI_ERROR_WAIT_TIMEOUT, DXGI_OUTDUPL_FRAME_INFO};

            let _ = &self.device;

            unsafe {
                let mut frame_info = DXGI_OUTDUPL_FRAME_INFO::default();
                let mut resource = None;
                let wait_ms = if self.has_frame { 0 } else { 50 };
                let acquire = self.duplication.AcquireNextFrame(wait_ms, &mut frame_info, &mut resource);

                if let Err(err) = acquire {
                    if err.code() == DXGI_ERROR_WAIT_TIMEOUT && self.has_frame {
                        return Ok(());
                    }

                    return Err(());
                }

                if frame_info.LastPresentTime == 0 {
                    let _ = self.duplication.ReleaseFrame();

                    if self.has_frame {
                        return Ok(());
                    }

                    return Err(());
                }

                let copy_result = (|| -> Result<(), ()> {
                    let res = resource.ok_or(())?;
                    let texture: ID3D11Texture2D = res.cast().map_err(|_| ())?;
                    self.context.CopyResource(&self.staging, &texture);

                    let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
                    self.context
                        .Map(&self.staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                        .map_err(|_| ())?;

                    let row_bytes = self.width as usize * 4;
                    let src_pitch = mapped.RowPitch as usize;
                    let src_ptr = mapped.pData as *const u8;

                    if src_ptr.is_null() || src_pitch < row_bytes {
                        self.context.Unmap(&self.staging, 0);
                        return Err(());
                    }

                    for y in 0..self.height as usize {
                        let src_row = std::slice::from_raw_parts(src_ptr.add(y * src_pitch), row_bytes);
                        let dst_start = y * row_bytes;
                        self.last_bgra[dst_start..dst_start + row_bytes].copy_from_slice(src_row);
                    }

                    self.context.Unmap(&self.staging, 0);
                    self.has_frame = true;
                    Ok(())
                })();

                let _ = self.duplication.ReleaseFrame();
                copy_result
            }
        }
    }

    fn with_full_screen_bgra<T>(
        mut f: impl FnMut(u32, u32, &[u8]) -> Result<T, ErrorInfo>,
    ) -> Result<T, ErrorInfo> {
        use std::cell::RefCell;

        thread_local! {
            static CACHED_DIB: RefCell<Option<(i32, i32, MemoryDib)>> = const { RefCell::new(None) };
        }

        let (origin_x, origin_y, width, height) = full_screen_metrics()?;
        let width = width as i32;
        let height = height as i32;

        if let Some(out) = try_with_dxgi_full_screen_bgra(width as u32, height as u32, &mut f) {
            return out;
        }

        CACHED_DIB.with(|cell| {
            let mut slot = cell.borrow_mut();
            let needs_create = match slot.as_ref() {
                Some((cw, ch, _)) => *cw != width || *ch != height,
                None => true,
            };

            if needs_create {
                *slot = Some((width, height, MemoryDib::create(width, height)?));
            }

            let dib = &slot.as_ref().unwrap().2;
            let screen_dc = unsafe { GetDC(None) };

            if screen_dc.0.is_null() {
                return Err(win32_failure("GetDC"));
            }

            let result = unsafe {
                BitBlt(
                    dib.dc,
                    0,
                    0,
                    width,
                    height,
                    Some(screen_dc),
                    origin_x,
                    origin_y,
                    SRCCOPY,
                )
            };
            let last_error = unsafe { GetLastError() }.0;
            unsafe { ReleaseDC(None, screen_dc) };

            result.map_err(|error| {
                ErrorInfo::new(
                    error_kind::BACKEND_ERROR,
                    format!("BitBlt failed for the virtual screen (Win32 error {last_error}): {error}"),
                )
            })?;

            f(width as u32, height as u32, dib.bytes())
        })
    }

    fn resolve(window: &WindowInfo) -> Result<HWND, ErrorInfo> {
        let hwnd = enumerate::parse_handle(&window.handle).ok_or_else(|| {
            ErrorInfo::new(
                error_kind::TARGET_NOT_FOUND,
                format!("invalid window handle {:?}", window.handle),
            )
        })?;

        if !unsafe { IsWindow(Some(hwnd)) }.as_bool() {
            return Err(ErrorInfo::new(
                error_kind::TARGET_NOT_FOUND,
                "target window closed before capture",
            ));
        }

        if !enumerate::is_same_window(&window.handle, window.pid) {
            return Err(ErrorInfo::new(
                error_kind::TARGET_NOT_FOUND,
                "target window handle was reused before capture",
            ));
        }

        Ok(hwnd)
    }

    fn reject_excluded(hwnd: HWND) -> Result<(), ErrorInfo> {
        let mut cloaked = 0u32;
        let cloaked_ok = unsafe {
            DwmGetWindowAttribute(
                hwnd,
                DWMWA_CLOAKED,
                (&mut cloaked as *mut u32).cast(),
                size_of::<u32>() as u32,
            )
        }
        .is_ok();
        if cloaked_ok && cloaked != 0 {
            return Err(ErrorInfo::new(
                error_kind::CAPTURE_EXCLUDED,
                "the window is cloaked by the desktop compositor",
            ));
        }

        let mut affinity = 0u32;
        if unsafe { GetWindowDisplayAffinity(hwnd, &mut affinity) }.is_ok()
            && affinity & (WDA_EXCLUDEFROMCAPTURE.0 | WDA_MONITOR.0) != 0
        {
            return Err(ErrorInfo::new(
                error_kind::CAPTURE_EXCLUDED,
                "the window opts out of screen capture",
            ));
        }

        Ok(())
    }

    fn capture_size(hwnd: HWND, window: &WindowInfo) -> Result<(i32, i32), ErrorInfo> {
        let mut rect = RECT::default();
        if unsafe { GetWindowRect(hwnd, &mut rect) }.is_ok() {
            let width = rect.right - rect.left;
            let height = rect.bottom - rect.top;
            if width > 0 && height > 0 {
                return Ok((width, height));
            }
        }

        let width = window.bounds.width;
        let height = window.bounds.height;
        if width <= 0 || height <= 0 {
            return Err(ErrorInfo::new(
                error_kind::INVALID_REQUEST,
                format!("window has an empty capture area ({width}x{height})"),
            ));
        }

        Ok((width, height))
    }

    fn render(hwnd: HWND, dib: &MemoryDib, width: i32, height: i32) -> Result<(), ErrorInfo> {
        let printed = unsafe { PrintWindow(hwnd, dib.dc, PW_RENDERFULLCONTENT) } != 0;
        if printed && !is_blank(dib.bytes()) {
            return Ok(());
        }

        if !unsafe { IsWindow(Some(hwnd)) }.as_bool() {
            return Err(ErrorInfo::new(
                error_kind::TARGET_NOT_FOUND,
                "target window closed during capture",
            ));
        }

        blit(hwnd, dib, width, height)?;
        if is_blank(dib.bytes()) {
            return Err(ErrorInfo::new(
                error_kind::CAPTURE_EXCLUDED,
                "PrintWindow and BitBlt both produced an empty frame; the window may be capture-protected",
            ));
        }

        Ok(())
    }

    fn blit(hwnd: HWND, dib: &MemoryDib, width: i32, height: i32) -> Result<(), ErrorInfo> {
        let window_dc = unsafe { GetWindowDC(Some(hwnd)) };
        if window_dc.0.is_null() {
            if !unsafe { IsWindow(Some(hwnd)) }.as_bool() {
                return Err(ErrorInfo::new(
                    error_kind::TARGET_NOT_FOUND,
                    "target window closed during capture",
                ));
            }

            return Err(win32_failure("GetWindowDC"));
        }

        let rop = ROP_CODE(SRCCOPY.0 | CAPTUREBLT.0);
        let result = unsafe { BitBlt(dib.dc, 0, 0, width, height, Some(window_dc), 0, 0, rop) };
        let last_error = unsafe { GetLastError() }.0;
        unsafe { ReleaseDC(Some(hwnd), window_dc) };

        result.map_err(|error| {
            ErrorInfo::new(
                error_kind::BACKEND_ERROR,
                format!("BitBlt failed (Win32 error {last_error}): {error}"),
            )
        })
    }

    fn is_blank(bytes: &[u8]) -> bool {
        bytes
            .chunks_exact(4)
            .all(|pixel| pixel[0] == 0 && pixel[1] == 0 && pixel[2] == 0)
    }

    fn win32_failure(context: &str) -> ErrorInfo {
        let code = unsafe { GetLastError() }.0;
        ErrorInfo::new(
            error_kind::BACKEND_ERROR,
            format!("{context} failed (Win32 error {code})"),
        )
    }

    struct MemoryDib {
        dc: HDC,
        bitmap: HBITMAP,
        previous: HGDIOBJ,
        bits: *mut c_void,
        len: usize,
    }

    impl MemoryDib {
        fn create(width: i32, height: i32) -> Result<Self, ErrorInfo> {
            let len = pixel_bytes(width, height)?;
            let dc = unsafe { CreateCompatibleDC(None) };
            if dc.0.is_null() {
                return Err(win32_failure("CreateCompatibleDC"));
            }

            let info = BITMAPINFO {
                bmiHeader: BITMAPINFOHEADER {
                    biSize: size_of::<BITMAPINFOHEADER>() as u32,
                    biWidth: width,
                    biHeight: -height,
                    biPlanes: 1,
                    biBitCount: 32,
                    biCompression: BI_RGB.0,
                    biSizeImage: len as u32,
                    ..Default::default()
                },
                ..Default::default()
            };

            let mut bits: *mut c_void = ptr::null_mut();
            let bitmap = match unsafe {
                CreateDIBSection(Some(dc), &info, DIB_RGB_COLORS, &mut bits, None, 0)
            } {
                Ok(bitmap) if !bitmap.0.is_null() => bitmap,
                Ok(_) => {
                    let failure = win32_failure("CreateDIBSection");
                    unsafe {
                        let _ = DeleteDC(dc);
                    }
                    return Err(failure);
                }
                Err(error) => {
                    unsafe {
                        let _ = DeleteDC(dc);
                    }
                    return Err(ErrorInfo::new(
                        error_kind::BACKEND_ERROR,
                        format!("CreateDIBSection failed: {error}"),
                    ));
                }
            };

            let previous = unsafe { SelectObject(dc, HGDIOBJ::from(bitmap)) };
            if previous.0.is_null() || bits.is_null() {
                let failure = win32_failure("SelectObject");
                unsafe {
                    let _ = DeleteObject(HGDIOBJ::from(bitmap));
                    let _ = DeleteDC(dc);
                }
                return Err(failure);
            }

            Ok(Self {
                dc,
                bitmap,
                previous,
                bits,
                len,
            })
        }

        fn bytes(&self) -> &[u8] {
            unsafe { std::slice::from_raw_parts(self.bits.cast::<u8>(), self.len) }
        }
    }

    impl Drop for MemoryDib {
        fn drop(&mut self) {
            unsafe {
                if !self.previous.0.is_null() {
                    SelectObject(self.dc, self.previous);
                }

                let _ = DeleteObject(HGDIOBJ::from(self.bitmap));
                let _ = DeleteDC(self.dc);
            }
        }
    }

    fn pixel_bytes(width: i32, height: i32) -> Result<usize, ErrorInfo> {
        if width <= 0 || height <= 0 {
            return Err(ErrorInfo::new(
                error_kind::INVALID_REQUEST,
                format!("window has an empty capture area ({width}x{height})"),
            ));
        }

        (width as usize)
            .checked_mul(height as usize)
            .and_then(|pixels| pixels.checked_mul(4))
            .filter(|bytes| *bytes <= u32::MAX as usize)
            .ok_or_else(|| {
                ErrorInfo::new(
                    error_kind::INVALID_REQUEST,
                    "window capture area is too large",
                )
            })
    }
}

#[cfg(test)]
mod tests {
    use super::{dib_to_rgba, encode_png};
    use crate::protocol::error_kind;

    #[test]
    fn encode_png_writes_signature_and_ihdr_dimensions() {
        let rgba = [255, 0, 0, 255, 0, 255, 0, 255];
        let png = encode_png(2, 1, &rgba).expect("encode succeeds");

        assert!(png.len() > 8);
        assert_eq!(&png[..8], b"\x89PNG\r\n\x1a\n");
        assert_eq!(&png[12..16], b"IHDR");
        assert_eq!(u32::from_be_bytes(png[16..20].try_into().unwrap()), 2);
        assert_eq!(u32::from_be_bytes(png[20..24].try_into().unwrap()), 1);
        assert_eq!(png[24], 8);
        assert_eq!(png[25], 6);
    }

    #[test]
    fn encode_png_rejects_mismatched_buffer() {
        let error = encode_png(2, 2, &[0, 0, 0, 255]).unwrap_err();
        assert_eq!(error.kind, error_kind::INVALID_REQUEST);
    }

    #[test]
    fn dib_to_rgba_converts_top_down_bgra() {
        let dib = [1, 2, 3, 0, 4, 5, 6, 0];
        let rgba = dib_to_rgba(2, 1, &dib, true).expect("conversion succeeds");
        assert_eq!(rgba, [3, 2, 1, 255, 6, 5, 4, 255]);
    }

    #[test]
    fn dib_to_rgba_flips_bottom_up_rows() {
        let dib = [4, 5, 6, 0, 1, 2, 3, 0];
        let rgba = dib_to_rgba(1, 2, &dib, false).expect("conversion succeeds");
        assert_eq!(rgba, [3, 2, 1, 255, 6, 5, 4, 255]);
    }

    #[test]
    fn dib_to_rgba_rejects_wrong_length() {
        let error = dib_to_rgba(2, 2, &[0, 0, 0, 0], true).unwrap_err();
        assert_eq!(error.kind, error_kind::INVALID_REQUEST);
    }
}
