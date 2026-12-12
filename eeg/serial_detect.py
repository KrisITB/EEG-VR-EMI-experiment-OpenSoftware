"""
Auto-detect the OpenBCI USB dongle COM port.

This module provides functionality to automatically find the serial port
associated with the OpenBCI USB dongle, which is essential for establishing
communication with the EEG hardware.
"""
import os
import logging
import serial.tools.list_ports

logger = logging.getLogger("eeg-vr-emi.serial_detect")

def find_openbci_port() -> str | None:
    """
    Scan COM ports for OpenBCI USB dongle (FTDI chip).

    This function iterates over available serial ports and inspects their 
    descriptions to identify the OpenBCI dongle. It also allows for an 
    environmental override if a specific port is provided by the user.

    Returns
    -------
    str | None
        The port name (e.g., 'COM3' or '/dev/ttyUSB0') if the OpenBCI 
        dongle is detected or configured. Returns None if no appropriate 
        device is found.
    """
    # Check for manual override in environment variables.
    # This is helpful for testing or bypassing auto-detection in complex setups.
    env_port = os.getenv("SERIAL_PORT")
    if env_port:
        logger.info(f"Using manual serial port from env: {env_port}")
        return env_port

    logger.debug("Scanning for OpenBCI USB dongle (FTDI)...")
    
    # Iterate through all available COM ports.
    for port in serial.tools.list_ports.comports():
        description = port.description.lower()
        
        # OpenBCI dongles use FTDI chips, so we check the description for "ftdi", 
        # "usb serial", or check if the device name includes "ttyusb" (common on Linux).
        if "ftdi" in description or "usb serial" in description or "ttyusb" in port.device.lower():
            logger.info(f"Auto-detected OpenBCI dongle on: {port.device} ({port.description})")
            return port.device

    # If the loop finishes without finding a matching device, return None.
    logger.warning("No OpenBCI USB dongle detected.")
    return None
