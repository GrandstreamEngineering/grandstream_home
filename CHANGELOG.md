# CHANGELOG
## Unreleased

### Added

- Digital input sensors for alarm input, open door signal, door state and doorbell call
- DI port state initialization from device snapshot at startup
- Key event entities (doorbell key, admin key, quick keys)
- Digital input device triggers with active/inactive/any direction
- GWN managed switch support (GWN78xx): zeroconf discovery for PoE and non-PoE models
- GWN switch port enable/disable and PoE mode control switches
- GWN switch device sensors: CPU/memory usage, CPU/system temperature, uptime
- GWN switch PoE power sensors (total/remaining) and per-port rate/link speed sensors
- GWN switch firmware update entity, reboot and PoE soft reboot buttons
- GWN switch block/unblock client services with MAC filter management

### Changed

- Hide legacy di_x alarm triggers, merge into digital input triggers
- Rename DI labels to Digital Input
- Bump grandstream-home-api requirement to >=0.1.9

## v1.0.2

### Added

- Support GDS373X

## v1.0.1

### Added

- Door unlock functionality
- Account sensor
- Support GSC356X

### Changed

### Fixed

## v1.0.0

### Added

- First version

### Changed

### Fixed
