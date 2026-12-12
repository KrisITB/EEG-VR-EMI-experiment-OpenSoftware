"""
Signal processing wrappers for BrainFlow DataFilter.

Filters are applied only for display (WebSocket dashboard) while raw data is
saved. The live display pipeline follows the OpenBCI GUI default filter
settings: bandstop off, bandpass 5-50 Hz Butterworth order 4, then BrainFlow
environmental noise removal for both 50 Hz and 60 Hz.
"""

import numpy as np
from brainflow.data_filter import DataFilter, FilterTypes, NoiseTypes
from scipy import signal as scipy_signal


OPENBCI_GUI_BANDPASS_LOW_HZ = 5.0
OPENBCI_GUI_BANDPASS_HIGH_HZ = 50.0
OPENBCI_GUI_FILTER_ORDER = 4
OPENBCI_GUI_FILTER_RIPPLE = 1.0
OPENBCI_GUI_ENV_NOISE_MODE = "50_and_60"
OPENBCI_GUI_FILTER_PROFILE = "openbci_gui_streaming_5_50hz_order4_env_48_52_58_62_v2"
OPENBCI_ENV_FILTER_HALF_WIDTH_HZ = 2.0


class StreamingDisplayFilter:
    """Persistent causal filter state for the live dashboard signal.

    BrainFlow's convenience filters operate on complete arrays and do not
    expose their internal delay state. Reapplying them to a sliding window and
    emitting its tail creates a new endpoint transient on every poll. This
    implementation uses equivalent causal Butterworth stages with retained
    per-channel SOS state so the result is independent of WebSocket/poll chunk
    boundaries.
    """

    VALID_MODES = {"raw", "notch", "hp", "full"}

    def __init__(
        self,
        *,
        channel_count: int,
        sample_rate_hz: int,
        filter_mode: str,
        mains_freq: int = 50,
        env_noise_mode: str = OPENBCI_GUI_ENV_NOISE_MODE,
    ) -> None:
        self.channel_count = int(channel_count)
        self.sample_rate_hz = int(sample_rate_hz)
        self.filter_mode = str(filter_mode)
        self.mains_freq = int(mains_freq)
        self.env_noise_mode = str(env_noise_mode)
        if self.channel_count <= 0:
            raise ValueError("channel_count must be positive")
        if self.sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive")
        if self.filter_mode not in self.VALID_MODES:
            raise ValueError(f"Unknown display filter mode: {self.filter_mode}")
        self._stages = self._design_stages()
        self._states: list[np.ndarray | None] = [None] * len(self._stages)

    def _design_stages(self) -> tuple[np.ndarray, ...]:
        if self.filter_mode == "raw":
            return ()

        stages: list[np.ndarray] = []
        if self.filter_mode == "hp":
            cutoff = min(OPENBCI_GUI_BANDPASS_LOW_HZ, self.sample_rate_hz / 2.0 - 1.0)
            if cutoff <= 0:
                raise ValueError("sample rate is too low for the 5 Hz high-pass filter")
            stages.append(
                scipy_signal.butter(
                    OPENBCI_GUI_FILTER_ORDER,
                    cutoff,
                    btype="highpass",
                    fs=self.sample_rate_hz,
                    output="sos",
                )
            )
        elif self.filter_mode == "full":
            low, high = _safe_bandpass_edges(
                self.sample_rate_hz,
                OPENBCI_GUI_BANDPASS_LOW_HZ,
                OPENBCI_GUI_BANDPASS_HIGH_HZ,
            )
            stages.append(
                scipy_signal.butter(
                    OPENBCI_GUI_FILTER_ORDER,
                    (low, high),
                    btype="bandpass",
                    fs=self.sample_rate_hz,
                    output="sos",
                )
            )

        if self.filter_mode in {"notch", "full"}:
            nyquist_hz = self.sample_rate_hz / 2.0
            for noise_type in _noise_types_for_mode(self.env_noise_mode, self.mains_freq):
                frequency_hz = 60.0 if noise_type == NoiseTypes.SIXTY else 50.0
                low_hz = frequency_hz - OPENBCI_ENV_FILTER_HALF_WIDTH_HZ
                high_hz = frequency_hz + OPENBCI_ENV_FILTER_HALF_WIDTH_HZ
                if high_hz >= nyquist_hz or low_hz <= 0:
                    continue
                bandstop = scipy_signal.butter(
                    OPENBCI_GUI_FILTER_ORDER,
                    (low_hz, high_hz),
                    btype="bandstop",
                    fs=self.sample_rate_hz,
                    output="sos",
                )
                # BrainFlow's environmental remover is a 4th-order zero-phase
                # Butterworth bandstop at 48-52 or 58-62 Hz. A live stream
                # cannot run backward in time; cascading the same causal stage
                # twice reproduces the zero-phase filter's magnitude response
                # while retaining persistent, chunk-independent state.
                stages.extend((bandstop, bandstop.copy()))
        return tuple(np.asarray(stage, dtype=np.float64) for stage in stages)

    def process(self, data: np.ndarray) -> np.ndarray:
        """Filter one consecutive ``(channels, samples)`` chunk."""

        source = np.asarray(data, dtype=np.float64)
        was_one_dimensional = source.ndim == 1
        if was_one_dimensional:
            source = source[np.newaxis, :]
        if source.ndim != 2 or source.shape[0] != self.channel_count:
            raise ValueError(
                f"data must have shape ({self.channel_count}, samples)"
            )
        output = np.ascontiguousarray(source, dtype=np.float64).copy()
        if output.shape[1] == 0 or not self._stages:
            return output[0] if was_one_dimensional else output

        for stage_index, stage in enumerate(self._stages):
            states = self._states[stage_index]
            if states is None:
                base_state = scipy_signal.sosfilt_zi(stage)
                states = np.stack(
                    [base_state * output[channel, 0] for channel in range(self.channel_count)]
                )
            for channel in range(self.channel_count):
                output[channel], states[channel] = scipy_signal.sosfilt(
                    stage,
                    output[channel],
                    zi=states[channel],
                )
            self._states[stage_index] = states
        return output[0] if was_one_dimensional else output


def _as_filter_copy(data: np.ndarray) -> np.ndarray:
    """
    Create a C-contiguous copy of the data as float64.

    BrainFlow's filtering functions typically modify arrays in-place and require
    the data to be C-contiguous and of type float64.

    Parameters
    ----------
    data : np.ndarray
        The input data array.

    Returns
    -------
    np.ndarray
        A copied, C-contiguous array of type np.float64.
    """
    return np.ascontiguousarray(data, dtype=np.float64).copy()


def _safe_bandpass_edges(fs: int, low: float, high: float) -> tuple[float, float]:
    """
    Validate and clamp bandpass filter edges against the Nyquist frequency.

    Parameters
    ----------
    fs : int
        The sampling frequency in Hz.
    low : float
        The requested low-cut frequency in Hz.
    high : float
        The requested high-cut frequency in Hz.

    Returns
    -------
    tuple of (float, float)
        A tuple containing the validated (low, high) cutoff frequencies.

    Raises
    ------
    ValueError
        If the resulting high cutoff is less than or equal to the low cutoff.
    """
    # The Nyquist frequency is half the sampling rate; the maximum resolvable frequency.
    nyquist = float(fs) / 2.0
    
    # Ensure the low cut is strictly positive (at least 0.01 Hz) to prevent DC instability.
    safe_low = max(0.01, float(low))
    
    # Ensure the high cut is strictly below the Nyquist frequency.
    safe_high = min(float(high), nyquist - 1.0)
    
    if safe_high <= safe_low:
        raise ValueError(f"Invalid bandpass range {low}-{high} Hz for sample rate {fs} Hz")
    return safe_low, safe_high


def openbci_gui_bandpass_filter(
    data: np.ndarray,
    fs: int,
    low: float = OPENBCI_GUI_BANDPASS_LOW_HZ,
    high: float = OPENBCI_GUI_BANDPASS_HIGH_HZ,
    order: int = OPENBCI_GUI_FILTER_ORDER,
) -> np.ndarray:
    """
    Apply the OpenBCI GUI default bandpass filter.

    OpenBCI GUI uses BrainFlow's causal Butterworth bandpass with ripple 1.0.
    Original array is not mutated; a copy is returned.

    Parameters
    ----------
    data : np.ndarray
        The input EEG data array.
    fs : int
        The sampling frequency of the data in Hz.
    low : float, optional
        The low-cut frequency. Defaults to OPENBCI_GUI_BANDPASS_LOW_HZ (5.0 Hz).
    high : float, optional
        The high-cut frequency. Defaults to OPENBCI_GUI_BANDPASS_HIGH_HZ (50.0 Hz).
    order : int, optional
        The filter order. Defaults to OPENBCI_GUI_FILTER_ORDER (4).

    Returns
    -------
    np.ndarray
        The bandpass-filtered data array.
    """
    if len(data) == 0:
        return data

    filtered = _as_filter_copy(data)
    safe_low, safe_high = _safe_bandpass_edges(fs, low, high)
    
    # Note: OpenBCI GUI explicitly uses a standard (causal) Butterworth filter,
    # not a zero-phase filter, to process live incoming blocks.
    DataFilter.perform_bandpass(
        filtered,
        fs,
        safe_low,
        safe_high,
        order,
        FilterTypes.BUTTERWORTH.value,
        OPENBCI_GUI_FILTER_RIPPLE,
    )
    return filtered


def _noise_types_for_mode(mode: str, mains_freq: int) -> list[NoiseTypes]:
    """
    Resolve a descriptive noise filter mode into a list of BrainFlow NoiseTypes.

    Parameters
    ----------
    mode : str
        The descriptive mode string (e.g., '50', 'both', 'none', 'detected').
    mains_freq : int
        The system's detected mains frequency, used if the mode is 'detected'.

    Returns
    -------
    list of NoiseTypes
        The corresponding BrainFlow enum values representing the targeted noise frequencies.

    Raises
    ------
    ValueError
        If the provided mode string is unknown.
    """
    normalized = (mode or "").strip().lower().replace("-", "_")
    if normalized in {"none", "off", "disabled"}:
        return []
    if normalized in {"50", "fifty", "50hz", "fifty_hz"}:
        return [NoiseTypes.FIFTY]
    if normalized in {"60", "sixty", "60hz", "sixty_hz"}:
        return [NoiseTypes.SIXTY]
    if normalized in {"both", "50_60", "50_and_60", "fifty_and_sixty"}:
        return [NoiseTypes.FIFTY, NoiseTypes.SIXTY]
    if normalized in {"detected", "regional", "mains"}:
        return [NoiseTypes.SIXTY if int(mains_freq) == 60 else NoiseTypes.FIFTY]
    raise ValueError(f"Unknown environmental noise filter mode: {mode}")


def openbci_gui_environmental_noise_filter(
    data: np.ndarray,
    fs: int,
    *,
    mode: str = OPENBCI_GUI_ENV_NOISE_MODE,
    mains_freq: int = 50,
) -> np.ndarray:
    """
    Apply OpenBCI GUI environmental noise removal.

    The GUI default is FIFTY_AND_SIXTY, represented here by applying the same
    BrainFlow environmental-noise remover for 50 Hz and 60 Hz in sequence.

    Parameters
    ----------
    data : np.ndarray
        The input EEG data array.
    fs : int
        The sampling frequency of the data in Hz.
    mode : str, optional
        The mode string determining which mains frequencies to remove.
        Defaults to OPENBCI_GUI_ENV_NOISE_MODE ("50_and_60").
    mains_freq : int, optional
        The fallback frequency if mode is set to 'detected'. Defaults to 50.

    Returns
    -------
    np.ndarray
        The data array with environmental noise removed.
    """
    if len(data) == 0:
        return data

    filtered = _as_filter_copy(data)
    
    # Sequentially apply the environmental noise filter for each targeted frequency.
    for noise_type in _noise_types_for_mode(mode, mains_freq):
        DataFilter.remove_environmental_noise(filtered, fs, noise_type.value)
    return filtered


def openbci_gui_highpass_filter(
    data: np.ndarray,
    fs: int,
    cutoff: float = OPENBCI_GUI_BANDPASS_LOW_HZ,
    order: int = OPENBCI_GUI_FILTER_ORDER,
) -> np.ndarray:
    """
    Apply a Highpass filter (e.g. 5Hz) for DC offset removal.
    """
    if len(data) == 0:
        return data

    filtered = _as_filter_copy(data)
    nyquist = float(fs) / 2.0
    safe_cutoff = min(max(0.01, float(cutoff)), nyquist - 1.0)
    
    DataFilter.perform_highpass(
        filtered,
        fs,
        safe_cutoff,
        order,
        FilterTypes.BUTTERWORTH.value,
        OPENBCI_GUI_FILTER_RIPPLE,
    )
    return filtered


def process_for_display(
    data: np.ndarray,
    fs: int,
    mains_freq: int = 50,
    env_noise_mode: str = OPENBCI_GUI_ENV_NOISE_MODE,
    filter_mode: str = "full",
) -> np.ndarray:
    """
    Full OpenBCI GUI-style pipeline for dashboard display.

    Parameters
    ----------
    data : np.ndarray
        The raw EEG data array to process for live rendering.
    fs : int
        The sampling frequency in Hz.
    mains_freq : int, optional
        The regional mains frequency (used if env_noise_mode is 'detected'). Defaults to 50.
    env_noise_mode : str, optional
        The string configuring which environmental noise removal to apply.
        Defaults to OPENBCI_GUI_ENV_NOISE_MODE.
    filter_mode : str, optional
        The filtering mode: 'raw', 'notch', 'hp', or 'full'. Defaults to 'full'.

    Returns
    -------
    np.ndarray
        The fully processed signal, ready for display on the dashboard UI.
    """
    if len(data) == 0 or filter_mode == "raw":
        return data

    filtered = _as_filter_copy(data)

    if filter_mode in ("hp", "full"):
        if filter_mode == "hp":
            filtered = openbci_gui_highpass_filter(filtered, fs)
        else:
            filtered = openbci_gui_bandpass_filter(filtered, fs)
    
    if filter_mode in ("notch", "full"):
        filtered = openbci_gui_environmental_noise_filter(
            filtered,
            fs,
            mode=env_noise_mode,
            mains_freq=mains_freq,
        )
    return filtered
