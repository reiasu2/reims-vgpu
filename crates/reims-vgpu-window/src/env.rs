//! The `REIMS_VGPU_WINDOW_*` variables, read once per process. An unset or unparsable value is
//! the default.
//!
//! - `REIMS_VGPU_WINDOW_BORDERLESS`: `1`, `true`, `yes` or `on`, in any case, makes each
//!   window a borderless one that fills its screen. Default: titled windows.
//! - `REIMS_VGPU_WINDOW_LOCK_ASPECT`: the same switch values lock a titled window's aspect
//!   ratio to the guest mode. Default: freely resizable.
//! - `REIMS_VGPU_WINDOW_SCREENS`: a comma-separated list of host screen indices (spaces
//!   allowed): display i opens on the screen the list's i-th entry names. One bad entry unsets
//!   the whole list. Default: display i on screen i (`screens::pick_screen`).
//! - `REIMS_VGPU_WINDOW_REFRESH_RATE`: a refresh rate in hertz, above 0 and at most 1000, such
//!   as `60` or `59.94`: each window's display offers every size at that one rate alone, at most
//!   its screen's (reims-vgpu-graphics' `Screen::fixed_rate`), titled or borderless. Default: the
//!   screen's rates.
//! - `REIMS_VGPU_WINDOW_IMPL`: on macOS, `sdl`, in any case, opens SDL3's window (`sdl`) in
//!   place of AppKit's, in a build with the `macos-sdl` feature, on by default (one without it
//!   logs that, and opens AppKit's). Default: AppKit's. Linux has SDL3's alone, and reads no
//!   value.
//! - `REIMS_VGPU_WINDOW_CAPTURE`: `0`, `false`, `no` or `off`, in any case, turns capture off:
//!   the window leaves the keyboard and pointer ungrabbed. `1`, `true`,
//!   `yes` or `on` turns it on. Default: [`CAPTURE_DEFAULT`]. reims-ctl sets it from a VM's
//!   settings.
//! - `REIMS_VGPU_WINDOW_FIXED_MODE`: `1`, `true`, `yes` or `on`, in any case, decouples the
//!   guest's display mode from the window's pixel size so the display keeps offering the
//!   configured resolution (e.g. 5120x2880 HiDPI supersampled into a 4K borderless window) and
//!   scales the frame on the GPU. Default: off.
//! - `REIMS_VGPU_WINDOW_RELEASE_KEYS`: an additional release shortcut for SDL's windows on
//!   Windows and Linux, such as `Ctrl+Shift+F12`. Reims-Go's capture shortcut plugin can supply
//!   it through its own namespace. The built-in release chord remains available.

use std::sync::OnceLock;

/// The borderless switch's variable.
pub const BORDERLESS_VAR: &str = "REIMS_VGPU_WINDOW_BORDERLESS";
/// The aspect ratio lock switch's variable.
pub const LOCK_ASPECT_VAR: &str = "REIMS_VGPU_WINDOW_LOCK_ASPECT";
/// The screen list's variable.
pub const SCREENS_VAR: &str = "REIMS_VGPU_WINDOW_SCREENS";
/// The window implementation's variable (macOS).
pub const IMPL_VAR: &str = "REIMS_VGPU_WINDOW_IMPL";
/// The set refresh rate's variable.
pub const REFRESH_RATE_VAR: &str = "REIMS_VGPU_WINDOW_REFRESH_RATE";
/// The highest refresh rate the variable takes, in hertz.
pub const REFRESH_RATE_MAX_HZ: f64 = 1000.0;
/// The capture switch's variable.
pub const CAPTURE_VAR: &str = "REIMS_VGPU_WINDOW_CAPTURE";
/// The fixed guest mode switch's variable.
pub const FIXED_MODE_VAR: &str = "REIMS_VGPU_WINDOW_FIXED_MODE";
/// The extra release shortcut for Windows and Linux SDL windows.
pub const RELEASE_KEYS_VAR: &str = "REIMS_VGPU_WINDOW_RELEASE_KEYS";
/// The same shortcut supplied through the Reims-Go capture shortcut plugin.
const PLUGIN_RELEASE_KEYS_VAR: &str = "REIMS_PLUGIN_LOCAL_CAPTURE_SHORTCUT_KEYS";
/// The plugin's switch for releasing input when the mouse leaves the window.
const PLUGIN_RELEASE_ON_LEAVE_VAR: &str = "REIMS_PLUGIN_LOCAL_CAPTURE_SHORTCUT_RELEASE_ON_LEAVE";

/// Whether the window may grab the keyboard and lock the game pointer by default.
pub const CAPTURE_DEFAULT: bool = true;
/// What the variables say.
#[derive(Clone, Debug, PartialEq)]
pub struct Settings {
    /// Borderless windows that fill their screens.
    pub borderless: bool,
    /// Whether a titled window's resize keeps the guest mode's aspect ratio.
    pub lock_aspect: bool,
    /// The host screen of each display, by port; empty when unset.
    pub screens: Vec<usize>,
    /// Which window a display opens on macOS.
    pub window_impl: WindowImpl,
    /// The one refresh rate each display offers, in thousandths of a hertz; `None` when unset.
    pub refresh_mhz: Option<u32>,
    /// Whether the window may grab the keyboard and lock the game pointer.
    pub capture: bool,
    /// Keep offering the configured guest resolution instead of following the window's pixels.
    pub fixed_mode: bool,
    /// Additional release shortcut text for the SDL window.
    pub release_keys: Option<String>,
    /// Release input when the mouse leaves the SDL window.
    pub release_on_leave: bool,
}

impl Default for Settings {
    fn default() -> Settings {
        Settings {
            borderless: false,
            lock_aspect: false,
            screens: Vec::new(),
            window_impl: WindowImpl::AppKit,
            refresh_mhz: None,
            capture: CAPTURE_DEFAULT,
            fixed_mode: false,
            release_keys: None,
            release_on_leave: false,
        }
    }
}

/// Which window a display opens on macOS (`REIMS_VGPU_WINDOW_IMPL`). Linux has SDL3's alone.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum WindowImpl {
    /// AppKit's window, view and events (`shell`, `view`).
    #[default]
    AppKit,
    /// SDL3's window, over Cocoa, with the macOS extensions (`sdl`).
    Sdl,
}

/// The window implementation a value names: SDL3's for `sdl`, in any case and spaces aside, else
/// AppKit's.
pub fn parse_impl(value: Option<&str>) -> WindowImpl {
    match value {
        Some(value) if value.trim().eq_ignore_ascii_case("sdl") => WindowImpl::Sdl,
        _ => WindowImpl::AppKit,
    }
}

/// The settings the variables' values give, each `None` where unset.
pub fn parse(borderless: Option<&str>, screens: Option<&str>) -> Settings {
    Settings {
        borderless: borderless.is_some_and(parse_switch),
        screens: screens.and_then(parse_screens).unwrap_or_default(),
        ..Settings::default()
    }
}

/// Whether the aspect ratio lock switch is on.
pub fn parse_lock_aspect(value: Option<&str>) -> bool {
    value.is_some_and(parse_switch)
}

/// A refresh rate in hertz, spaces aside, in thousandths of a hertz: `None` for one that is not
/// a number above 0 and at most [`REFRESH_RATE_MAX_HZ`].
pub fn parse_refresh_rate(value: Option<&str>) -> Option<u32> {
    let hz = value?.trim().parse::<f64>().ok()?;
    if !(hz.is_finite() && hz > 0.0 && hz <= REFRESH_RATE_MAX_HZ) {
        return None;
    }
    #[expect(
        clippy::as_conversions,
        reason = "a rate above 0 and at most 1000 Hz, rounded to nearest: at most 1 000 000"
    )]
    let mhz = (hz * 1000.0).round() as u32;
    (mhz > 0).then_some(mhz)
}

/// Whether a switch's value turns it on.
fn parse_switch(value: &str) -> bool {
    let value = value.trim();
    ["1", "true", "yes", "on"]
        .iter()
        .any(|on| value.eq_ignore_ascii_case(on))
}

/// A list of screen indices, or `None` if any entry is not one.
fn parse_screens(value: &str) -> Option<Vec<usize>> {
    value
        .split(',')
        .map(|entry| entry.trim().parse::<usize>().ok())
        .collect()
}

/// Whether the window may grab the keyboard and lock the game pointer. Default on.
pub fn parse_capture(value: Option<&str>) -> bool {
    value.is_none_or(|value| {
        !["0", "false", "no", "off"]
            .iter()
            .any(|off| value.trim().eq_ignore_ascii_case(off))
    })
}

/// Whether fixed guest mode is on (`1`, `true`, `yes` or `on`, in any case); default off.
pub fn parse_fixed_mode(value: Option<&str>) -> bool {
    value.is_some_and(parse_switch)
}

/// The process's settings, read from its environment the first time they are asked for. A
/// value that is not UTF-8 counts as unset.
pub fn settings() -> &'static Settings {
    static SETTINGS: OnceLock<Settings> = OnceLock::new();
    SETTINGS.get_or_init(|| {
        let var = |name: &str| std::env::var(name).ok();
        let (borderless, screens) = (var(BORDERLESS_VAR), var(SCREENS_VAR));
        Settings {
            lock_aspect: parse_lock_aspect(var(LOCK_ASPECT_VAR).as_deref()),
            window_impl: parse_impl(var(IMPL_VAR).as_deref()),
            refresh_mhz: parse_refresh_rate(var(REFRESH_RATE_VAR).as_deref()),
            capture: parse_capture(var(CAPTURE_VAR).as_deref()),
            fixed_mode: parse_fixed_mode(var(FIXED_MODE_VAR).as_deref()),
            release_keys: var(RELEASE_KEYS_VAR).or_else(|| var(PLUGIN_RELEASE_KEYS_VAR)),
            release_on_leave: var(PLUGIN_RELEASE_ON_LEAVE_VAR)
                .as_deref()
                .is_some_and(parse_switch),
            ..parse(borderless.as_deref(), screens.as_deref())
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Unset or unparsable values are the defaults
    #[test]
    fn unset_or_unparsable_values_are_the_defaults() {
        assert_eq!(parse(None, None), Settings::default());
        assert_eq!(parse(Some("maybe"), Some("one,two")), Settings::default());
        assert_eq!(parse(Some(""), Some("")), Settings::default());
    }

    /// Borderless is on for 1, true, yes and on, in any case
    #[test]
    fn borderless_takes_the_usual_words() {
        for on in ["1", "true", "TRUE", "Yes", "on", "ON", " on "] {
            assert!(parse(Some(on), None).borderless, "{on:?}");
        }
        for off in ["0", "false", "no", "off", "2", "enabled", "y"] {
            assert!(!parse(Some(off), None).borderless, "{off:?}");
        }
    }

    #[test]
    fn aspect_lock_takes_the_usual_words_and_defaults_off() {
        for on in ["1", "true", "yes", "on", "TRUE", " Yes ", "\tON\n"] {
            assert!(parse_lock_aspect(Some(on)), "{on:?}");
        }
        for off in ["0", "false", "no", "off", "", " ", "maybe"] {
            assert!(!parse_lock_aspect(Some(off)), "{off:?}");
        }
        assert!(!parse_lock_aspect(None));
        assert!(!Settings::default().lock_aspect);
    }

    /// The screen list is comma-separated indices, spaces allowed; one bad entry unsets it
    #[test]
    fn the_screen_list_is_all_or_nothing() {
        assert_eq!(parse(None, Some("1,0")).screens, vec![1, 0]);
        assert_eq!(parse(None, Some(" 2 , 0,1 ")).screens, vec![2, 0, 1]);
        assert_eq!(parse(None, Some("3")).screens, vec![3]);
        for bad in ["1,,0", "1,0,", "1;0", "-1,0", "1,x", "1.5", ","] {
            assert_eq!(
                parse(None, Some(bad)).screens,
                Vec::<usize>::new(),
                "{bad:?}"
            );
        }
    }

    /// The refresh rate is a number of hertz above 0 and at most 1000, decimals and spaces
    /// allowed; anything else is unset
    #[test]
    fn the_refresh_rate_is_a_positive_number_of_hertz() {
        assert_eq!(parse_refresh_rate(Some("60")), Some(60_000));
        assert_eq!(parse_refresh_rate(Some(" 120 ")), Some(120_000));
        assert_eq!(parse_refresh_rate(Some("59.94")), Some(59_940));
        assert_eq!(parse_refresh_rate(Some("1000")), Some(1_000_000));
        assert_eq!(parse_refresh_rate(None), None);
        for bad in [
            "", "0", "-60", "0.0001", "1000.5", "nan", "inf", "60Hz", "sixty", "6O",
        ] {
            assert_eq!(parse_refresh_rate(Some(bad)), None, "{bad:?}");
        }
    }

    /// The window is AppKit's unless the variable names SDL3's
    #[test]
    fn the_window_is_appkits_unless_sdl_is_named() {
        for sdl in ["sdl", "SDL", " Sdl "] {
            assert_eq!(parse_impl(Some(sdl)), WindowImpl::Sdl, "{sdl:?}");
        }
        for other in ["", "appkit", "sdl3", "1", "cocoa"] {
            assert_eq!(parse_impl(Some(other)), WindowImpl::AppKit, "{other:?}");
        }
        assert_eq!(parse_impl(None), WindowImpl::AppKit);
    }

    /// The settings are read once and kept
    #[test]
    fn the_settings_are_read_once() {
        assert!(std::ptr::eq(settings(), settings()));
    }
}
