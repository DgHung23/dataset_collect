Local changes to the vendored upstream (see UPSTREAM_COMMIT):

* camera.py: every device lookup uses a fresh libusb context (`_find_camera`).
  pyusb's shared context never sees re-plugged devices inside Docker (no udev
  hotplug events), so the camera could not reconnect after unplug/replug.
* camera.py: removed the upstream fallback that grabbed any USB device with
  >= 2 interfaces (e.g. the UVC webcam) and reconfigured it when the camera
  was not found.
* camera.py: the USB device listing on "camera not found" logs at debug level.
