"""Configuration keys shared by the boiler coordinator and radiator thermostats."""

MINIMUM_CAPACITY = "boiler_minimum_capacity_w"
OVERRIDE_WAIT = "boiler_capacity_override_wait_min"
OVERRIDE_DEFICIT = "boiler_capacity_override_deficit_c"
PUMP_OVERRUN = "boiler_pump_overrun_sec"

RADIATOR_RATING = "radiator_capacity_dt50_w"
HELPER_ENABLED = "boiler_capacity_helper_enabled"
HELPER_ALLOWANCE = "boiler_capacity_helper_allowance_c"
HELPER_MAX_TEMP = "boiler_capacity_helper_max_temp_c"
HELPER_MAX_TEMP_LIMIT = 35

DEFAULT_OVERRIDE_WAIT = 30
DEFAULT_OVERRIDE_DEFICIT = 1.0
DEFAULT_PUMP_OVERRUN = 60
DEFAULT_HELPER_ALLOWANCE = 1.0
