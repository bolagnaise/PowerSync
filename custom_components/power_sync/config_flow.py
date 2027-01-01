"""Config flow for PowerSync integration."""

from __future__ import annotations

import json
import logging
import math
from typing import Any
from uuid import uuid4

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult, section
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from homeassistant.helpers.selector import (
    BooleanSelector,
    DateSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)

from .history_migration import (
    apply_history_relink,
    format_history_relink_summary,
    preview_history_relink,
)
from .curtailment_config import normalize_curtailment_export_threshold_cents
from .solplanet_meter_curtailment import (
    resolve_solplanet_meter,
    solplanet_meter_devices,
)
from .solar_production import (
    ENABLED as SOLAR_STOP_ENABLED, ENTITIES as SOLAR_STOP_ENTITIES,
    ALL_PV as SOLAR_STOP_ALL_PV, validate_production_entities,
)
from .demand_charge_config import (
    normalize_demand_charge_billing_day,
    normalize_demand_charge_days,
)
from .monitoring import async_prepare_monitoring_handoff, finish_monitoring_handoff
from . import tesla_electric
from .powerwall_host import normalize_powerwall_gateway_host
from .tesla_force_tariff import (
    configured_force_discharge_prices,
    validate_force_discharge_prices,
)
from .tesla_ble_mapping import (
    TeslaBleMappingError,
    configured_ble_prefixes,
    parse_tesla_ble_vehicle_mapping,
)
from .tesla_export_limit import powerwall_limit_covers
from .settings_metadata import (
    merge_optimization_section_input,
    submitted_live_settings,
)
from .zerohero import zerohero_plan_from_entry
from .flow_power import (
    custom_export_defaults,
    has_custom_export_tiers,
    validate_flow_power_plan_selection,
)
from .optimization.ai_summary import AISummaryError, apply_ai_summary_settings, configured_openai_model, configured_local_timeout, configured_auto_refresh_interval
from .optimization.chatgpt_auth import get_chatgpt_auth
from .optimization.cost_neutral import parse_cost_neutral_daily_target
from .amber_smartshift.flow import AmberSetupMixin, AmberOptionsMixin
from .const import (
    DOMAIN,
    CONF_DISPLAY_CURRENCY,
    DISPLAY_CURRENCIES,
    DISPLAY_CURRENCY_AUTOMATIC,
    CONF_AMBER_API_TOKEN,
    CONF_AMBER_SITE_ID,
    CONF_AMBER_FORECAST_TYPE,
    CONF_BATTERY_CURTAILMENT_ENABLED,
    CONF_CURTAILMENT_EXPORT_THRESHOLD_CENTS,
    CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
    DEFAULT_CURTAILMENT_EXPORT_THRESHOLD_CENTS,
    DEFAULT_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
    CONF_AUTO_UPDATE_ENABLED,
    CONF_AUTO_UPDATE_TIME,
    DEFAULT_AUTO_UPDATE_TIME,
    CONF_CLOUD_FLOW_REPORT,
    CONF_CLOUD_FLOW_GRID_ENTITY,
    CONF_CLOUD_FLOW_SOLAR_ENTITY,
    CONF_CLOUD_FLOW_BATTERY_POWER_ENTITY,
    CONF_CLOUD_FLOW_BATTERY_SOC_ENTITY,
    CONF_CLOUD_FLOW_LOAD_ENTITY,
    CONF_CLOUD_FLOW_INVERT_GRID,
    CONF_TESLEMETRY_API_TOKEN,
    CONF_POWERSYNC_CLIENT_INSTANCE_ID,
    CONF_TESLA_ENERGY_SITE_ID,
    CONF_POWERWALL_LOCAL_IP,
    CONF_POWERWALL_LOCAL_PAIRED,
    CONF_POWERWALL_OFFGRID_AS_CURTAILMENT,
    CONF_AUTO_SYNC_ENABLED,
    CONF_DEMAND_CHARGE_ENABLED,
    CONF_DEMAND_CHARGE_RATE,
    CONF_DEMAND_CHARGE_START_TIME,
    CONF_DEMAND_CHARGE_END_TIME,
    CONF_DEMAND_CHARGE_DAYS,
    CONF_DEMAND_CHARGE_BILLING_DAY,
    CONF_DEMAND_CHARGE_APPLY_TO,
    CONF_DEMAND_ARTIFICIAL_PRICE,
    CONF_DEMAND_ALLOW_GRID_CHARGING,
    CONF_DAILY_SUPPLY_CHARGE,
    CONF_MONTHLY_SUPPLY_CHARGE,
    CONF_TESLA_API_PROVIDER,
    CONF_TESLA_FORCE_DISCHARGE_BUY_PRICE,
    CONF_TESLA_FORCE_DISCHARGE_SELL_PRICE,
    TESLA_PROVIDER_TESLEMETRY,
    TESLA_PROVIDER_FLEET_API,
    TESLA_PROVIDER_POWERSYNC,
    CONF_TESLA_EV_API_PROVIDER,
    CONF_TESLA_EV_TELEMETRY_TOKEN,
    TESLA_EV_API_PROVIDER_NONE,
    TESLA_EV_API_PROVIDER_FLEET_API,
    TESLA_EV_API_PROVIDER_TESLEMETRY,
    AMBER_API_BASE_URL,
    TESLEMETRY_API_BASE_URL,
    FLEET_API_BASE_URL,
    CONF_FLEET_API_BASE_URL,
    POWERSYNC_API_BASE_URL,
    POWERSYNC_AUTH_START_URL,
    powersync_auth_start_url,
    POWERSYNC_AUTH_ME_URL,
    # Battery system selection
    CONF_BATTERY_SYSTEM,
    CONF_BATTERY_CONNECTION_PROFILE,
    CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID,
    CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY,
    CONF_SOLPLANET_METER_DEVICE_ID,
    CONF_BATTERY_SENSOR_DISPLAY_MODE,
    BATTERY_SENSOR_DISPLAY_RECOMMENDED,
    BATTERY_SENSOR_DISPLAY_MODES,
    BATTERY_SYSTEM_TESLA,
    BATTERY_SYSTEM_SIGENERGY,
    BATTERY_SYSTEM_SUNGROW,
    BATTERY_SYSTEM_FOXESS,
    BATTERY_SYSTEM_ALPHAESS,
    BATTERY_SYSTEM_ESY_SUNHOME,
    BATTERY_SYSTEM_SOLAX,
    BATTERY_SYSTEM_SAJ_H2,
    BATTERY_SYSTEM_FRONIUS_RESERVA,
    BATTERY_SYSTEM_NEOVOLT,
    BATTERY_SYSTEM_SOLPLANET,
    BATTERY_SYSTEM_SOLAREDGE,
    BATTERY_SYSTEM_ANKER_SOLIX,
    BATTERY_SYSTEM_CUSTOM,
    BATTERY_SYSTEMS,
    CONF_CUSTOM_BATTERY_LEVEL_ENTITY,
    CONF_CUSTOM_BATTERY_POWER_ENTITY,
    CONF_CUSTOM_GRID_POWER_ENTITY,
    CONF_CUSTOM_SOLAR_POWER_ENTITY,
    CONF_CUSTOM_LOAD_POWER_ENTITY,
    CONF_ESY_CONFIG_ENTRY_ID,
    # Solax battery system configuration
    CONF_SOLAX_CONFIG_ENTRY_ID,
    CONF_SOLAX_ENTITY_PREFIX,
    CONF_SOLAX_BATTERY_CAPACITY_KWH,
    CONF_SOLAX_BATTERY_NOMINAL_V,
    CONF_SOLAX_MAX_CHARGE_CURRENT_A,
    CONF_SOLAX_MAX_DISCHARGE_CURRENT_A,
    DEFAULT_SOLAX_BATTERY_CAPACITY_KWH,
    DEFAULT_SOLAX_BATTERY_NOMINAL_V,
    DEFAULT_SOLAX_MAX_CHARGE_CURRENT_A,
    DEFAULT_SOLAX_MAX_DISCHARGE_CURRENT_A,
    # SAJ H2 battery system configuration
    CONF_SAJ_CONFIG_ENTRY_ID,
    CONF_SAJ_BATTERY_CAPACITY_KWH,
    DEFAULT_SAJ_BATTERY_CAPACITY_KWH,
    CONF_SAJ_INVERTER_RATED_KW,
    DEFAULT_SAJ_INVERTER_RATED_KW,
    # Fronius GEN24 storage battery system configuration
    CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID,
    CONF_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
    CONF_FRONIUS_RESERVA_MAX_CHARGE_KW,
    CONF_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
    DEFAULT_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
    DEFAULT_FRONIUS_RESERVA_MAX_CHARGE_KW,
    DEFAULT_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
    # Neovolt battery system configuration
    CONF_NEOVOLT_CONFIG_ENTRY_ID,
    CONF_NEOVOLT_CONFIG_ENTRY_IDS,
    CONF_NEOVOLT_MAX_CHARGE_KW,
    CONF_NEOVOLT_MAX_DISCHARGE_KW,
    CONF_NEOVOLT_BATTERY_CAPACITIES_KWH,
    CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW,
    CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
    CONF_NEOVOLT_SOC_BALANCE_TOLERANCE,
    DEFAULT_NEOVOLT_MAX_CHARGE_KW,
    DEFAULT_NEOVOLT_MAX_DISCHARGE_KW,
    DEFAULT_NEOVOLT_SURPLUS_BALANCER_MODE,
    DEFAULT_NEOVOLT_SOC_BALANCE_TOLERANCE,
    NEOVOLT_SURPLUS_BALANCER_MODES,
    CONF_SOLPLANET_CONFIG_ENTRY_ID,
    CONF_SOLPLANET_PROFILE_EXPLICIT,
    CONF_SOLPLANET_BATTERY_CAPACITY_KWH,
    CONF_SOLPLANET_INVERTER_AC_LIMIT_KW,
    CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
    CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
    DEFAULT_SOLPLANET_BATTERY_CAPACITY_KWH,
    DEFAULT_SOLPLANET_INVERTER_AC_LIMIT_KW,
    DEFAULT_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
    DEFAULT_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
    CONF_SOLAREDGE_HOST,
    CONF_SOLAREDGE_PORT,
    CONF_SOLAREDGE_SLAVE_ID,
    CONF_SOLAREDGE_RATED_POWER_W,
    CONF_SOLAREDGE_FOLLOWER_UNIT_IDS,
    CONF_SOLAREDGE_ENTITY_PREFIX,
    CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED,
    DEFAULT_SOLAREDGE_PORT,
    DEFAULT_SOLAREDGE_SLAVE_ID,
    DEFAULT_SOLAREDGE_RATED_POWER_W,
    # Anker Solix battery system configuration
    CONF_ANKER_SOLIX_CONNECTION_TYPE,
    CONF_ANKER_SOLIX_MODBUS_HOST,
    CONF_ANKER_SOLIX_MODBUS_PORT,
    CONF_ANKER_SOLIX_MODBUS_SLAVE_ID,
    CONF_ANKER_SOLIX_CONFIG_ENTRY_ID,
    CONF_ANKER_SOLIX_ENTITY_PREFIX,
    CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
    CONF_ANKER_SOLIX_MAX_CHARGE_KW,
    CONF_ANKER_SOLIX_MAX_DISCHARGE_KW,
    ANKER_SOLIX_CONNECTION_TYPES,
    ANKER_SOLIX_CONNECTION_MODBUS,
    ANKER_SOLIX_CONNECTION_OFFICIAL_HA,
    ANKER_SOLIX_CONNECTION_CLOUD_HA,
    DEFAULT_ANKER_SOLIX_MODBUS_PORT,
    DEFAULT_ANKER_SOLIX_MODBUS_SLAVE_ID,
    DEFAULT_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
    DEFAULT_ANKER_SOLIX_MAX_CHARGE_KW,
    DEFAULT_ANKER_SOLIX_MAX_DISCHARGE_KW,
    # AlphaESS battery system configuration
    CONF_ALPHAESS_MODBUS_HOST,
    CONF_ALPHAESS_MODBUS_PORT,
    CONF_ALPHAESS_MODBUS_SLAVE_ID,
    CONF_ALPHAESS_EXPORT_LIMIT_KW,
    CONF_ALPHAESS_DC_CURTAILMENT_ENABLED,
    CONF_ALPHAESS_MODEL,
    DEFAULT_ALPHAESS_MODBUS_PORT,
    DEFAULT_ALPHAESS_MODBUS_SLAVE_ID,
    CONF_ALPHAESS_CLOUD_ENABLED,
    CONF_ALPHAESS_CLOUD_APP_ID,
    CONF_ALPHAESS_CLOUD_APP_SECRET,
    CONF_ALPHAESS_CLOUD_SERIAL,
    CONF_ALPHAESS_CONNECTION_TYPE,
    ALPHAESS_CONNECTION_MODBUS_CLOUD,
    ALPHAESS_CONNECTION_CLOUD_ONLY,
    # Sungrow battery system configuration
    CONF_SUNGROW_CONNECTION_TYPE,
    CONF_SUNGROW_HOST,
    CONF_SUNGROW_PORT,
    CONF_SUNGROW_SLAVE_ID,
    DEFAULT_SUNGROW_PORT,
    DEFAULT_SUNGROW_IHOMEMANAGER_PORT,
    DEFAULT_SUNGROW_SLAVE_ID,
    SUNGROW_CONNECTION_DIRECT,
    SUNGROW_CONNECTION_IHOMEMANAGER,
    SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE,
    CONF_SUNGROW_IHOMEMANAGER_HOST,
    CONF_SUNGROW_IHOMEMANAGER_PORT,
    SUNGROW_CONNECTION_TYPES,
    CONF_SUNGROW_HOST_2,
    CONF_SUNGROW_PORT_2,
    CONF_SUNGROW_SLAVE_ID_2,
    CONF_SUNGROW_GRID_INVERTER_SOC_CAP,
    CONF_SUNGROW_BATTERY_CAPACITY_1,
    CONF_SUNGROW_BATTERY_CAPACITY_2,
    # Sigenergy configuration
    CONF_SIGENERGY_USERNAME,
    CONF_SIGENERGY_PASSWORD,
    CONF_SIGENERGY_PASS_ENC,
    CONF_SIGENERGY_DEVICE_ID,
    CONF_SIGENERGY_CLOUD_REGION,
    CONF_SIGENERGY_STATION_ID,
    CONF_SIGENERGY_TARIFF_STATION_ID,
    CONF_SIGENERGY_TARIFF_STATION_SOURCE_ID,
    CONF_SIGENERGY_ACCESS_TOKEN,
    CONF_SIGENERGY_REFRESH_TOKEN,
    CONF_SIGENERGY_TOKEN_EXPIRES_AT,
    DEFAULT_SIGENERGY_CLOUD_REGION,
    SIGENERGY_CLOUD_REGIONS,
    SERVICE_RESTORE_NORMAL,
    # Sigenergy DC Curtailment via Modbus
    CONF_SIGENERGY_DC_CURTAILMENT_ENABLED,
    CONF_SIGENERGY_MODBUS_HOST,
    CONF_SIGENERGY_MODBUS_PORT,
    CONF_SIGENERGY_MODBUS_SLAVE_ID,
    CONF_SIGENERGY_EXPORT_LIMIT_KW,
    DEFAULT_SIGENERGY_MODBUS_PORT,
    DEFAULT_SIGENERGY_MODBUS_SLAVE_ID,
    CONF_AEMO_SPIKE_ENABLED,
    CONF_AEMO_REGION,
    CONF_AEMO_SPIKE_THRESHOLD,
    AEMO_REGIONS,
    # Flow Power configuration
    CONF_ELECTRICITY_PROVIDER,
    CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
    CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
    CONF_AGL_IMPORT_SCHEDULE,
    CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE,
    CONF_AGL_SUMMER_PEAK_IMPORT_RATE,
    CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE,
    CONF_AGL_WINTER_PEAK_IMPORT_RATE,
    AGL_IMPORT_SCHEDULE_AUSGRID_SEASONAL,
    AGL_IMPORT_SCHEDULE_MANUAL,
    AGL_IMPORT_SCHEDULES,
    DEFAULT_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
    DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
    CONF_FLOW_POWER_STATE,
    CONF_FLOW_POWER_PRICE_SOURCE,
    CONF_FLOWPOWER_API_KEY,
    CONF_FLOWPOWER_NMI,
    CONF_FLOWPOWER_NETWORK_TARIFF,
    CONF_AEMO_SENSOR_ENTITY,
    CONF_AEMO_SENSOR_5MIN,
    CONF_AEMO_SENSOR_30MIN,
    AEMO_SENSOR_5MIN_PATTERN,
    AEMO_SENSOR_30MIN_PATTERN,
    ELECTRICITY_PROVIDERS,
    CONF_GLOBIRD_EMAIL,
    CONF_GLOBIRD_PASSWORD,
    CONF_COVAU_POSTCODE,
    CONF_COVAU_PLAN_ID,
    CONF_COVAU_DISTRIBUTOR,
    CONF_COVAU_PLAN_RAW,
    CONF_COVAU_PLAN_SNAPSHOT,
    CONF_COVAU_IMPORT_ENERGY_ENTITY,
    CONF_COVAU_EXPORT_ENERGY_ENTITY,
    CONF_COVAU_MANUAL_TARIFF,
    CONF_NETWORK_EXPORT_MODE,
    CONF_NETWORK_EXPORT_LIMIT_ENTITY,
    CONF_NETWORK_EXPORT_STATUS_ENTITY,
    CONF_NETWORK_EXPORT_EXPIRY_ENTITY,
    CONF_NETWORK_EXPORT_SCHEDULE_ENTITY,
    CONF_NETWORK_EXPORT_PCC_POWER_ENTITY,
    CONF_NETWORK_EXPORT_SCOPE,
    CONF_NETWORK_EXPORT_FALLBACK_LIMIT_W,
    CONF_NETWORK_EXPORT_SAFETY_MARGIN_W,
    CONF_NETWORK_EXPORT_ALL_DER_ATTESTED,
    CONF_NETWORK_EXPORT_SITE_PHASE_COUNT,
    CONF_GLOBIRD_PLAN,
    GLOBIRD_PLANS,
    GLOBIRD_PLAN_NOT_ZEROHERO,
    GLOBIRD_PLAN_FOUR4FREE_CUSTOM,
    GLOBIRD_PLAN_ZEROHERO_CUSTOM,
    CONF_GLOBIRD_ZEROCHARGE_START,
    CONF_GLOBIRD_ZEROCHARGE_END,
    CONF_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH,
    CONF_GLOBIRD_ZEROHERO_START,
    CONF_GLOBIRD_ZEROHERO_END,
    CONF_GLOBIRD_ZEROHERO_EXPORT_CAP_KWH,
    CONF_GLOBIRD_ZEROHERO_SUPER_EXPORT_RATE,
    CONF_GLOBIRD_ZEROHERO_CREDIT_AMOUNT,
    CONF_GLOBIRD_ZEROHERO_IMPORT_LIMIT_KW,
    DEFAULT_GLOBIRD_ZEROHERO_START,
    DEFAULT_GLOBIRD_ZEROHERO_END,
    DEFAULT_GLOBIRD_ZEROHERO_EXPORT_CAP_KWH,
    DEFAULT_GLOBIRD_ZEROHERO_SUPER_EXPORT_RATE,
    DEFAULT_GLOBIRD_ZEROHERO_CREDIT_AMOUNT,
    DEFAULT_GLOBIRD_ZEROHERO_IMPORT_LIMIT_KW,
    DEFAULT_GLOBIRD_ZEROCHARGE_START,
    DEFAULT_GLOBIRD_ZEROCHARGE_END,
    DEFAULT_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH,
    FLOW_POWER_STATES,
    FLOW_POWER_PRICE_SOURCES,
    FLOW_POWER_KWATCH_REGIONS,
    # Flow Power PEA configuration
    CONF_PEA_ENABLED,
    CONF_FLOW_POWER_BASE_RATE,
    CONF_FLOW_POWER_EXPORT_RATE,
    CONF_FLOW_POWER_HAPPY_HOUR_END,
    CONF_FLOW_POWER_PLAN,
    CONF_PEA_CUSTOM_VALUE,
    FLOW_POWER_DEFAULT_BASE_RATE,
    FLOW_POWER_EXPORT_RATES,
    DEFAULT_FLOW_POWER_HAPPY_HOUR_END,
    FLOW_POWER_HAPPY_HOUR_END_OPTIONS,
    FLOW_POWER_PLAN_IDS,
    FLOW_POWER_PLAN_REGIONS,
    resolve_flow_power_happy_hour_end,
    # Export price boost configuration
    CONF_EXPORT_BOOST_ENABLED,
    CONF_EXPORT_PRICE_OFFSET,
    CONF_EXPORT_MIN_PRICE,
    CONF_EXPORT_BOOST_START,
    CONF_EXPORT_BOOST_END,
    CONF_EXPORT_BOOST_THRESHOLD,
    DEFAULT_EXPORT_BOOST_START,
    DEFAULT_EXPORT_BOOST_END,
    DEFAULT_EXPORT_BOOST_THRESHOLD,
    # Chip Mode configuration (inverse of export boost)
    CONF_CHIP_MODE_ENABLED,
    CONF_CHIP_MODE_START,
    CONF_CHIP_MODE_END,
    CONF_CHIP_MODE_THRESHOLD,
    DEFAULT_CHIP_MODE_START,
    DEFAULT_CHIP_MODE_END,
    DEFAULT_CHIP_MODE_THRESHOLD,
    # Spike protection configuration
    CONF_SPIKE_PROTECTION_ENABLED,
    # Forecast discrepancy alert
    CONF_FORECAST_DISCREPANCY_ALERT,
    CONF_FORECAST_DISCREPANCY_THRESHOLD,
    DEFAULT_FORECAST_DISCREPANCY_THRESHOLD,
    # Alpha: Force tariff mode toggle
    CONF_FORCE_TARIFF_MODE_TOGGLE,
    # Inverter curtailment configuration
    CONF_AC_INVERTER_CURTAILMENT_ENABLED,
    CONF_ADDITIONAL_SOLAR_ENABLED,
    CONF_ADDITIONAL_SOLAR_POWER_ENTITY,
    CONF_ADDITIONAL_SOLAR_SOURCE_IDENTITY,
    CONF_ADDITIONAL_SOLAR_LOAD_BASIS,
    CONF_INVERTER_BRAND,
    CONF_INVERTER_MODEL,
    CONF_INVERTER_HOST,
    CONF_INVERTER_ENTITY_PREFIX,
    CONF_SOLAREDGE_AC_POWER_ENTITIES,
    CONF_INVERTER_PORT,
    CONF_INVERTER_SLAVE_ID,
    CONF_INVERTER_TOKEN,
    CONF_INVERTER_RATED_POWER_W,
    CONF_INVERTER_FOLLOWER_UNIT_IDS,
    CONF_ENPHASE_USERNAME,
    CONF_ENPHASE_PASSWORD,
    CONF_ENPHASE_SERIAL,
    CONF_ENPHASE_NORMAL_PROFILE,
    CONF_ENPHASE_ZERO_EXPORT_PROFILE,
    CONF_ENPHASE_IS_INSTALLER,
    CONF_INVERTER_RESTORE_SOC,
    CONF_FRONIUS_LOAD_FOLLOWING,
    INVERTER_BRANDS,
    DEFAULT_INVERTER_PORT,
    DEFAULT_INVERTER_SLAVE_ID,
    DEFAULT_INVERTER_RESTORE_SOC,
    get_models_for_brand,
    get_brand_defaults,
    # Network Tariff configuration
    CONF_NETWORK_DISTRIBUTOR,
    CONF_NETWORK_TARIFF_CODE,
    CONF_NETWORK_USE_MANUAL_RATES,
    CONF_NETWORK_TARIFF_TYPE,
    CONF_NETWORK_FLAT_RATE,
    CONF_NETWORK_PEAK_RATE,
    CONF_NETWORK_SHOULDER_RATE,
    CONF_NETWORK_OFFPEAK_RATE,
    CONF_NETWORK_PEAK_START,
    CONF_NETWORK_PEAK_END,
    CONF_NETWORK_OFFPEAK_START,
    CONF_NETWORK_OFFPEAK_END,
    CONF_NETWORK_OTHER_FEES,
    CONF_NETWORK_INCLUDE_GST,
    NETWORK_TARIFF_TYPES,
    NETWORK_DISTRIBUTORS,
    ALL_NETWORK_TARIFFS,
    NETWORK_API_NAME,
    # Flow Power v2 tariff
    CONF_FP_NETWORK,
    CONF_FP_TARIFF_CODE,
    CONF_FP_TWAP_OVERRIDE,
    CONF_FP_BILLING_DAY,
    CONF_FP_AMBER_MARKUP,
    REGION_NETWORKS,
    DEFAULT_FP_AMBER_MARKUP,
    # Automations - OpenWeatherMap API for weather triggers
    CONF_OPENWEATHERMAP_API_KEY,
    CONF_WEATHER_LOCATION,
    CONF_WEATHER_ENTITY,
    CONF_WEATHER_DISPLAY_LOCATION,
    # EV Charging and OCPP configuration
    CONF_EV_CHARGING_ENABLED,
    CONF_EV_PROVIDER,
    EV_PROVIDER_FLEET_API,
    EV_PROVIDER_TESLA_BLE,
    EV_PROVIDER_TESLEMETRY_BT,
    EV_PROVIDER_BOTH,
    EV_PROVIDERS,
    CONF_TESLA_BLE_ENTITY_PREFIX,
    CONF_TESLA_BLE_VEHICLE_MAPPING,
    DEFAULT_TESLA_BLE_ENTITY_PREFIX,
    CONF_OCPP_ENABLED,
    CONF_OCPP_PORT,
    DEFAULT_OCPP_PORT,
    # Zaptec EV charger configuration
    CONF_ZAPTEC_CHARGER_ENTITY,
    CONF_ZAPTEC_INSTALLATION_ID,
    CONF_ZAPTEC_STANDALONE_ENABLED,
    CONF_ZAPTEC_USERNAME,
    CONF_ZAPTEC_PASSWORD,
    CONF_ZAPTEC_CHARGER_ID,
    CONF_ZAPTEC_INSTALLATION_ID_CLOUD,
    # Generic charger configuration
    CONF_GENERIC_CHARGER_ENABLED,
    CONF_GENERIC_CHARGER_SWITCH_ENTITY,
    CONF_GENERIC_CHARGER_AMPS_ENTITY,
    CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV,
    CONF_GENERIC_CHARGER_STATUS_ENTITY,
    CONF_GENERIC_CHARGER_POWER_ENTITY,
    CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
    DEFAULT_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
    CONF_GENERIC_CHARGER_SOC_ENTITY,
    CONF_GENERIC_CHARGER_SOC_ENTITY_2,
    CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH,
    # Sigenergy EV charger configuration
    CONF_SIGENERGY_CHARGER_ENABLED,
    CONF_SIGENERGY_BACKUP_STOP_ENABLED,
    CONF_EV_PAUSE_DURING_GRID_OUTAGE,
    DEFAULT_EV_PAUSE_DURING_GRID_OUTAGE,
    CONF_EV_STOP_ALL_DURING_GRID_OUTAGE,
    DEFAULT_EV_STOP_ALL_DURING_GRID_OUTAGE,
    CONF_SIGENERGY_CHARGER_TYPE,
    CONF_SIGENERGY_CHARGER_HOST,
    CONF_SIGENERGY_CHARGER_PORT,
    CONF_SIGENERGY_CHARGER_SLAVE_ID,
    CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY,
    CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY,
    DEFAULT_SIGENERGY_CHARGER_PORT,
    DEFAULT_SIGENERGY_CHARGER_SLAVE_ID,
    SIGENERGY_CHARGER_TYPES,
    SIGENERGY_CHARGER_EVAC,
    # Solcast Solar Forecast configuration
    CONF_NO_SOLAR_INSTALLED,
    CONF_SOLAR_NOWCAST_ENABLED,
    DEFAULT_SOLAR_NOWCAST_ENABLED,
    CONF_SOLAR_FORECAST_PROVIDER,
    DEFAULT_SOLAR_FORECAST_PROVIDER,
    SOLAR_FORECAST_PROVIDERS,
    CONF_SOLCAST_ENABLED,
    CONF_SOLCAST_API_KEY,
    CONF_SOLCAST_RESOURCE_ID,
    CONF_SOLCAST_ESTIMATE_TYPE,
    DEFAULT_SOLCAST_ESTIMATE_TYPE,
    SOLCAST_ESTIMATE_TYPES,
    CONF_SOLCAST_API_URL,
    CONF_SOLCAST_VERIFY_SSL,
    DEFAULT_SOLCAST_VERIFY_SSL,
    # Octopus Energy UK configuration
    CONF_OCTOPUS_PRODUCT,
    CONF_OCTOPUS_REGION,
    CONF_OCTOPUS_PRODUCT_CODE,
    CONF_OCTOPUS_TARIFF_CODE,
    CONF_OCTOPUS_EXPORT_PRODUCT_CODE,
    CONF_OCTOPUS_EXPORT_TARIFF_CODE,
    OCTOPUS_PRODUCTS,
    OCTOPUS_PRODUCT_CODES,
    OCTOPUS_EXPORT_PRODUCT_CODES,
    OCTOPUS_GSP_REGIONS,
    # Octopus Saving Sessions
    CONF_OCTOPUS_SAVING_SESSIONS_ENABLED,
    CONF_OCTOPUS_SAVING_SESSIONS_SOURCE,
    CONF_OCTOPUS_API_KEY,
    CONF_OCTOPUS_ACCOUNT_NUMBER,
    CONF_OCTOPUS_SAVING_SESSIONS_ENTITY,
    CONF_OCTOPUS_SAVING_SESSIONS_AUTO_JOIN,
    # Localvolts configuration
    CONF_LOCALVOLTS_API_KEY,
    CONF_LOCALVOLTS_PARTNER_ID,
    CONF_LOCALVOLTS_NMI,
    # EPEX Day-Ahead (EU) configuration
    CONF_EPEX_REGION,
    CONF_EPEX_SURCHARGE,
    CONF_EPEX_TAX_PERCENT,
    CONF_EPEX_EXPORT_RATE,
    CONF_EPEX_IMPORT_PRICE_ENTITY,
    CONF_EPEX_EXPORT_PRICE_ENTITY,
    CONF_EPEX_EXPORT_SOURCE,
    EPEX_EXPORT_SOURCE_FIXED_RATE,
    EPEX_EXPORT_SOURCES,
    EPEX_REGIONS,
    # Smart Optimization configuration
    CONF_BATTERY_MANAGEMENT_MODE,
    BATTERY_MODE_MANUAL,
    BATTERY_MODE_TOU_SYNC,
    BATTERY_MODE_SMART_OPT,
    BATTERY_MANAGEMENT_MODES,
    CONF_MONITORING_MODE,
    CONF_OPTIMIZATION_ENABLED,
    CONF_OPTIMIZATION_AUTO_APPLY_RESERVE,
    CONF_OPTIMIZATION_MANUAL_RESERVE,
    CONF_OPTIMIZATION_EV_INTEGRATION,
    CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA,
    CONF_OPTIMIZATION_LOAD_ENTITY,
    CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY,
    CONF_OPTIMIZATION_COST_FUNCTION,
    CONF_OPTIMIZATION_BACKUP_RESERVE,
    CONF_HARDWARE_BACKUP_RESERVE,
    CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
    CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
    CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED,
    CONF_OPTIMIZATION_DISABLE_IDLE,
    CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING,
    CONF_OPTIMIZATION_MAX_CHARGE_W,
    CONF_OPTIMIZATION_MAX_DISCHARGE_W,
    CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
    CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
    CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED,
    CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE,
    CONF_OPTIMIZATION_MIN_EXPORT_PRICE,
    CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP,
    CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS,
    CONF_AMBER_FORECAST_CONFIDENCE_ENABLED,
    DEFAULT_AMBER_FORECAST_CONFIDENCE_ENABLED,
    CONF_PROFIT_MAX_ENABLED,
    CONF_COST_NEUTRAL_ENABLED,
    CONF_COST_NEUTRAL_DAILY_TARGET,
    COST_NEUTRAL_DAILY_TARGET_MAX,
    CONF_BATTERY_GOAL,
    BATTERY_GOAL_OPTIONS,
    BATTERY_GOAL_STANDARD,
    CONF_CHARGE_BY_TIME_ENABLED,
    CONF_CHARGE_BY_TIME_TARGET_TIME,
    CONF_CHARGE_BY_TIME_TARGET_SOC,
    CONF_PROFIT_MAX_TARGET_TIME,
    CONF_PROFIT_MAX_TARGET_SOC,
    CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED,
    CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER,
    CONF_OPTIMIZATION_AI_SUMMARY_API_KEY,
    CONF_OPTIMIZATION_AI_SUMMARY_CLEAR_API_KEY,
    CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT,
    CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL,
    CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_TIMEOUT,
    CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL,
    CONF_OPTIMIZATION_AI_SUMMARY_OPENAI_MODEL,
    CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH,
    CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH_INTERVAL,
    CONF_OPTIMIZATION_BACKUP_ENERGY_WH,
    CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
    CONF_OPTIMIZATION_BACKUP_ENERGY_START,
    CONF_OPTIMIZATION_BACKUP_ENERGY_END,
    DEFAULT_OPTIMIZATION_AI_SUMMARY_PROVIDER,
    normalize_grid_charge_blackout_windows,
    COST_FUNCTION_COST,
    DEFAULT_OPTIMIZATION_BACKUP_RESERVE,
    DEFAULT_OPTIMIZATION_MIN_EXPORT_PRICE,
    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_WH,
    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_START,
    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_END,
    DEFAULT_CHARGE_BY_TIME_TARGET_TIME,
    DEFAULT_CHARGE_BY_TIME_TARGET_SOC,
    BATTERY_CAPACITY_DEFAULTS,
    BATTERY_POWER_DEFAULTS,
    # Optimization provider selection
    CONF_OPTIMIZATION_PROVIDER,
    OPT_PROVIDER_NATIVE,
    OPT_PROVIDER_POWERSYNC,
    OPTIMIZATION_PROVIDERS,
    OPTIMIZATION_PROVIDER_NATIVE_NAMES,
    # FoxESS battery system configuration
    CONF_FOXESS_HOST,
    CONF_FOXESS_PORT,
    CONF_FOXESS_SLAVE_ID,
    CONF_FOXESS_CONNECTION_TYPE,
    CONF_FOXESS_SERIAL_PORT,
    CONF_FOXESS_SERIAL_BAUDRATE,
    CONF_FOXESS_MODEL_FAMILY,
    CONF_FOXESS_DETECTED_MODEL,
    CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID,
    CONF_FOXESS_ENTITY_PREFIX,
    CONF_FOXESS_CLOUD_USERNAME,
    CONF_FOXESS_CLOUD_PASSWORD,
    CONF_FOXESS_CLOUD_DEVICE_SN,
    CONF_FOXESS_CLOUD_API_KEY,
    DEFAULT_FOXESS_PORT,
    DEFAULT_FOXESS_SLAVE_ID,
    DEFAULT_FOXESS_SERIAL_BAUDRATE,
    FOXESS_CONNECTION_TCP,
    FOXESS_CONNECTION_SERIAL,
    FOXESS_CONNECTION_CLOUD,
    FOXESS_CONNECTION_ENTITY,
    FOXESS_MODEL_H3_PRO,
    FOXESS_MODEL_H3_SMART,
    FOXESS_MODEL_FAMILIES,
    # GoodWe battery system configuration
    CONF_GOODWE_HOST,
    CONF_GOODWE_PORT,
    CONF_GOODWE_PROTOCOL,
    CONF_GOODWE_EMS_ENTITY_PREFIX,
    CONF_GOODWE_EMS_CONTROL_MODE,
    CONF_GOODWE_CURTAILMENT_METHOD,
    CONF_GOODWE_NEGATIVE_IMPORT_ENABLED,
    GOODWE_CURTAILMENT_EXPORT_LIMIT,
    GOODWE_CURTAILMENT_EMS_LOAD_FOLLOWING,
    GOODWE_EMS_CONTROL_DIRECT,
    GOODWE_EMS_CONTROL_ENTITY,
    DEFAULT_GOODWE_PORT_UDP,
    DEFAULT_GOODWE_PORT_TCP,
    BATTERY_SYSTEM_GOODWE,
    # NZ Electricity provider configuration
    CONF_NZ_RETAILER,
    CONF_NZ_DISTRIBUTION_ZONE,
    CONF_NZ_PEAK_RATE,
    CONF_NZ_SHOULDER_RATE,
    CONF_NZ_OFFPEAK_RATE,
    CONF_NZ_PEAK_EXPORT,
    CONF_NZ_OFFPEAK_EXPORT,
    CONF_NZ_DAILY_SUPPLY,
    NZ_RETAILERS,
    NZ_DISTRIBUTION_ZONES,
)
from .solcast_proxy import SolcastUrlError, normalize_solcast_api_url
from .battery_goal import battery_goal_flags, battery_goal_from_flags
from .battery_backend.profiles import (
    PROFILE_REGISTRY,
    profiles_for_system,
    resolve_connection_profile,
)
from .battery_backend.discovery import (
    discover_battery_sensor_catalog,
    discover_canonical_entities,
    infer_entity_prefix,
)
from .covau import (
    RETIRED_SOLARMAX_PLAN_IDS,
    SUPPORTED_SOLARMAX_PLANS,
    async_fetch_covau_plan,
    covau_plan_candidates,
    normalize_covau_plan,
    validate_manual_covau_snapshot,
)
from .currency import (
    currency_for_provider,
    normalize_currency,
    selector_unit_for_provider,
)

# Combined network tariff key for config flow
CONF_NETWORK_TARIFF_COMBINED = "network_tariff_combined"
CUSTOM_TOU_PROVIDER_OPTIONS = ("agl", "globird", "aemo_vpp", "other", "tou_only")

_LOGGER = logging.getLogger(__name__)


def _tesla_electric_network_schema(current: str | None = None) -> vol.Schema:
    """Build the Tesla Electric network picker."""
    return vol.Schema({
        vol.Required(
            tesla_electric.CONF_NETWORK,
            default=current if current in tesla_electric.NETWORKS else vol.UNDEFINED,
        ): SelectSelector(SelectSelectorConfig(
            options=[
                SelectOptionDict(value=key, label=preset.label)
                for key, preset in tesla_electric.NETWORKS.items()
            ],
            mode=SelectSelectorMode.DROPDOWN,
        )),
    })


def _tesla_electric_plan_defaults(network: str) -> dict[str, Any]:
    """Return the published offer for a network as form values."""
    preset = tesla_electric.NETWORKS[network]
    return {
        tesla_electric.CONF_PEAK_RATE: preset.peak_rate,
        tesla_electric.CONF_PEAK_WINDOWS: preset.peak_windows,
        tesla_electric.CONF_MIDDAY_RATE: preset.midday_rate,
        tesla_electric.CONF_MIDDAY_WINDOWS: preset.midday_windows,
        tesla_electric.CONF_OFFPEAK_RATE: preset.offpeak_rate,
        tesla_electric.CONF_EXPORT_PERCENT: tesla_electric.DEFAULT_EXPORT_PERCENT,
        CONF_DAILY_SUPPLY_CHARGE: preset.daily_supply,
    }


def _tesla_electric_plan_schema(
    values: dict[str, Any], rate_unit: str, daily_unit: str
) -> vol.Schema:
    """Build the editable Tesla Electric plan form."""

    def number(unit: str, maximum: float) -> NumberSelector:
        return NumberSelector(NumberSelectorConfig(
            min=0, max=maximum, step=0.0001 if unit == daily_unit else 0.01,
            unit_of_measurement=unit, mode=NumberSelectorMode.BOX,
        ))

    fields = {
        tesla_electric.CONF_PEAK_RATE: (vol.Required, number(rate_unit, 200)),
        tesla_electric.CONF_PEAK_WINDOWS: (vol.Required, TextSelector()),
        # Optional: a network may have no midday rate.
        tesla_electric.CONF_MIDDAY_RATE: (vol.Optional, number(rate_unit, 200)),
        tesla_electric.CONF_MIDDAY_WINDOWS: (vol.Optional, TextSelector()),
        tesla_electric.CONF_OFFPEAK_RATE: (vol.Required, number(rate_unit, 200)),
        tesla_electric.CONF_EXPORT_PERCENT: (vol.Required, number("%", 100)),
        CONF_DAILY_SUPPLY_CHARGE: (vol.Optional, number(daily_unit, 20)),
    }
    return vol.Schema({
        marker(
            key,
            description=(
                {"suggested_value": values[key]}
                if values.get(key) not in (None, "") else None
            ),
        ): selector
        for key, (marker, selector) in fields.items()
    })


def _tesla_electric_settings(network: str, user_input: dict[str, Any]) -> dict[str, Any]:
    """Turn a submitted plan form into config entry settings.

    PowerSync only monitors on this plan (see tesla_electric.is_active). Tesla
    keeps the plan's rates on the Powerwall itself, so tariff sync is off.
    """
    return {
        CONF_ELECTRICITY_PROVIDER: tesla_electric.PROVIDER,
        tesla_electric.CONF_NETWORK: network,
        tesla_electric.CONF_PEAK_WINDOWS: "",
        tesla_electric.CONF_MIDDAY_WINDOWS: "",
        tesla_electric.CONF_MIDDAY_RATE: None,
        CONF_DAILY_SUPPLY_CHARGE: 0.0,
        **user_input,
        CONF_AEMO_REGION: tesla_electric.NETWORKS[network].region,
        CONF_AEMO_SPIKE_ENABLED: False,
        CONF_AUTO_SYNC_ENABLED: False,
        CONF_MONITORING_MODE: True,
    }


def _flow_power_form_selection(
    user_input: dict[str, Any], stored: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Preserve the complete stored contract when editing unrelated settings."""
    raw = dict(stored or {})
    plan_id = user_input.pop("flow_power_plan_id")
    if raw.get("plan_id") != plan_id:
        raw = {}
    raw.update(plan_id=plan_id, region=user_input.pop("flow_power_plan_region"))
    edit_tiers = user_input.pop("flow_power_tiered_export", None)
    if edit_tiers is False and plan_id == "account_specific":
        raw["overrides"] = {**raw.get("overrides", {}), "tiered_export_enabled": False}
    if edit_tiers and plan_id != "account_specific":
        raise ValueError("Custom tiers require Account-specific")
    return validate_flow_power_plan_selection(raw).to_dict(), edit_tiers is True


def _flow_power_custom_export_schema(
    raw: dict[str, Any], submitted: dict[str, Any] | None = None,
) -> vol.Schema:
    selection = validate_flow_power_plan_selection(raw)
    values = {
        **custom_export_defaults(selection.region),
        **selection.overrides,
        "effective_from": (selection.effective_from if "export_cap_kwh" in selection.overrides
                           else dt_util.now().date().isoformat()),
        **(submitted or {}),
    }
    fields = {vol.Required("effective_from", default=values["effective_from"]): DateSelector()}
    for key in ("premium_rate_c_per_kwh", "export_cap_kwh",
                "post_quota_rate_c_per_kwh", "outside_window_rate_c_per_kwh"):
        fields[vol.Required(key, default=values[key])] = NumberSelector(NumberSelectorConfig(
            min=0, step=0.001, mode=NumberSelectorMode.BOX,
            unit_of_measurement="kWh" if key == "export_cap_kwh" else "c/kWh",
        ))
    times = [f"{hour:02d}:{minute:02d}" for hour in range(24) for minute in (0, 30)]
    for key in ("export_window_start", "export_window_end"):
        fields[vol.Required(key, default=values[key])] = SelectSelector(SelectSelectorConfig(
            options=times if key.endswith("start") else [*times, "24:00"],
            mode=SelectSelectorMode.DROPDOWN,
        ))
    return vol.Schema(fields)


def _battery_goal_selector() -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(
        options=BATTERY_GOAL_OPTIONS,
        mode=SelectSelectorMode.LIST,
        translation_key=CONF_BATTERY_GOAL,
    ))


def _flow_power_custom_export_selection(
    raw: dict[str, Any], submitted: dict[str, Any],
) -> dict[str, Any]:
    terms = dict(submitted)
    effective_from = terms.pop("effective_from")
    return validate_flow_power_plan_selection({
        **raw, "effective_from": effective_from,
        "overrides": {**terms, "tiered_export_enabled": True},
    }).to_dict()

SUNGROW_LEGACY_DUAL_KEYS = (
    CONF_SUNGROW_HOST_2,
    CONF_SUNGROW_PORT_2,
    CONF_SUNGROW_SLAVE_ID_2,
    CONF_SUNGROW_GRID_INVERTER_SOC_CAP,
    CONF_SUNGROW_BATTERY_CAPACITY_1,
    CONF_SUNGROW_BATTERY_CAPACITY_2,
)

# Per-brand connection/detection keys. When the options flow switches the
# battery system we pop every OTHER brand's keys so a stale host/station/entry
# key can never re-activate the wrong coordinator (see the runtime guard
# _active_battery_system in __init__.py). Only connection-identifying keys are
# listed — brand-agnostic settings (backup reserve, tariff, EV) are left alone.
BATTERY_SYSTEM_CONNECTION_KEYS: dict[str, tuple[str, ...]] = {
    "amber_smartshift": ("amber_smartshift_email", "amber_smartshift_password", "amber_smartshift_site_id", "amber_smartshift_config_id", "amber_smartshift_managed", "amber_smartshift_allow_enable"),
    BATTERY_SYSTEM_TESLA: (CONF_TESLA_ENERGY_SITE_ID,),
    BATTERY_SYSTEM_SIGENERGY: (
        CONF_SIGENERGY_STATION_ID,
        CONF_SIGENERGY_MODBUS_HOST,
        CONF_SIGENERGY_MODBUS_PORT,
        CONF_SIGENERGY_MODBUS_SLAVE_ID,
    ),
    BATTERY_SYSTEM_SUNGROW: (
        CONF_SUNGROW_IHOMEMANAGER_HOST,
        CONF_SUNGROW_IHOMEMANAGER_PORT,
        CONF_SUNGROW_CONNECTION_TYPE,
        CONF_SUNGROW_HOST,
        CONF_SUNGROW_PORT,
        CONF_SUNGROW_SLAVE_ID,
    ),
    BATTERY_SYSTEM_FOXESS: (
        CONF_FOXESS_HOST,
        CONF_FOXESS_PORT,
        CONF_FOXESS_SLAVE_ID,
        CONF_FOXESS_CONNECTION_TYPE,
        CONF_FOXESS_SERIAL_PORT,
        CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID,
        CONF_FOXESS_ENTITY_PREFIX,
        CONF_FOXESS_CLOUD_API_KEY,
        CONF_FOXESS_CLOUD_DEVICE_SN,
    ),
    BATTERY_SYSTEM_GOODWE: (
        CONF_GOODWE_HOST,
        CONF_GOODWE_PORT,
        CONF_GOODWE_PROTOCOL,
        CONF_GOODWE_EMS_ENTITY_PREFIX,
        CONF_GOODWE_EMS_CONTROL_MODE,
        CONF_CUSTOM_SOLAR_POWER_ENTITY,
    ),
    BATTERY_SYSTEM_ALPHAESS: (
        CONF_ALPHAESS_MODBUS_HOST,
        CONF_ALPHAESS_MODBUS_PORT,
        CONF_ALPHAESS_MODBUS_SLAVE_ID,
    ),
    BATTERY_SYSTEM_ESY_SUNHOME: (CONF_ESY_CONFIG_ENTRY_ID,),
    BATTERY_SYSTEM_SOLAX: (
        CONF_SOLAX_CONFIG_ENTRY_ID,
        CONF_SOLAX_ENTITY_PREFIX,
    ),
    BATTERY_SYSTEM_SAJ_H2: (CONF_SAJ_CONFIG_ENTRY_ID,),
    BATTERY_SYSTEM_FRONIUS_RESERVA: (CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID,),
    BATTERY_SYSTEM_NEOVOLT: (
        CONF_NEOVOLT_CONFIG_ENTRY_ID,
        CONF_NEOVOLT_CONFIG_ENTRY_IDS,
    ),
    BATTERY_SYSTEM_SOLPLANET: (CONF_SOLPLANET_CONFIG_ENTRY_ID,),
    BATTERY_SYSTEM_SOLAREDGE: (
        CONF_SOLAREDGE_HOST,
        CONF_SOLAREDGE_PORT,
        CONF_SOLAREDGE_SLAVE_ID,
        CONF_SOLAREDGE_ENTITY_PREFIX,
    ),
    BATTERY_SYSTEM_ANKER_SOLIX: (
        CONF_ANKER_SOLIX_MODBUS_HOST,
        CONF_ANKER_SOLIX_MODBUS_PORT,
        CONF_ANKER_SOLIX_MODBUS_SLAVE_ID,
        CONF_ANKER_SOLIX_CONFIG_ENTRY_ID,
        CONF_ANKER_SOLIX_ENTITY_PREFIX,
    ),
}


def _build_globird_plan_schema(
    current: dict[str, Any] | None = None,
    *,
    rate_unit: str,
    currency_unit: str,
) -> vol.Schema:
    """Build the shared GloBird plan selector schema."""
    current = current or {}
    hour_options = [
        SelectOptionDict(value=f"{h:02d}:00", label=f"{h:02d}:00")
        for h in range(24)
    ]
    return vol.Schema(
        {
            vol.Required(
                CONF_GLOBIRD_PLAN,
                default=current.get(CONF_GLOBIRD_PLAN, GLOBIRD_PLAN_NOT_ZEROHERO),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in GLOBIRD_PLANS.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_GLOBIRD_ZEROHERO_START,
                default=current.get(
                    CONF_GLOBIRD_ZEROHERO_START,
                    DEFAULT_GLOBIRD_ZEROHERO_START,
                ),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=hour_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_GLOBIRD_ZEROHERO_END,
                default=current.get(
                    CONF_GLOBIRD_ZEROHERO_END,
                    DEFAULT_GLOBIRD_ZEROHERO_END,
                ),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=hour_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_GLOBIRD_ZEROHERO_EXPORT_CAP_KWH,
                default=current.get(
                    CONF_GLOBIRD_ZEROHERO_EXPORT_CAP_KWH,
                    DEFAULT_GLOBIRD_ZEROHERO_EXPORT_CAP_KWH,
                ),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.0,
                    max=100.0,
                    step=0.1,
                    unit_of_measurement="kWh",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_GLOBIRD_ZEROHERO_SUPER_EXPORT_RATE,
                default=current.get(
                    CONF_GLOBIRD_ZEROHERO_SUPER_EXPORT_RATE,
                    DEFAULT_GLOBIRD_ZEROHERO_SUPER_EXPORT_RATE,
                ),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.0,
                    max=100.0,
                    step=0.1,
                    unit_of_measurement=rate_unit,
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_GLOBIRD_ZEROHERO_CREDIT_AMOUNT,
                default=current.get(
                    CONF_GLOBIRD_ZEROHERO_CREDIT_AMOUNT,
                    DEFAULT_GLOBIRD_ZEROHERO_CREDIT_AMOUNT,
                ),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.0,
                    max=10.0,
                    step=0.01,
                    unit_of_measurement=currency_unit,
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_GLOBIRD_ZEROHERO_IMPORT_LIMIT_KW,
                default=current.get(
                    CONF_GLOBIRD_ZEROHERO_IMPORT_LIMIT_KW,
                    DEFAULT_GLOBIRD_ZEROHERO_IMPORT_LIMIT_KW,
                ),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.0,
                    max=5.0,
                    step=0.001,
                    unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_GLOBIRD_ZEROCHARGE_START,
                default=current.get(
                    CONF_GLOBIRD_ZEROCHARGE_START,
                    DEFAULT_GLOBIRD_ZEROCHARGE_START,
                ),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=hour_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_GLOBIRD_ZEROCHARGE_END,
                default=current.get(
                    CONF_GLOBIRD_ZEROCHARGE_END,
                    DEFAULT_GLOBIRD_ZEROCHARGE_END,
                ),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=hour_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH,
                default=current.get(
                    CONF_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH,
                    DEFAULT_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH,
                ),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.0,
                    max=200.0,
                    step=0.1,
                    unit_of_measurement="kWh",
                    mode=NumberSelectorMode.BOX,
                )
            ),
        }
    )


async def _validate_globird_credentials(email: str, password: str) -> str | None:
    """Validate GloBird portal credentials and return a config-flow error key."""
    from .globird_api import (
        GloBirdAuthError,
        GloBirdCaptchaRequired,
        GloBirdClient,
    )

    client = GloBirdClient()
    try:
        await client.authenticate(email, password)
    except GloBirdCaptchaRequired:
        return "captcha_required"
    except GloBirdAuthError:
        return "invalid_globird_auth"
    except Exception as err:
        _LOGGER.exception("GloBird portal credential validation failed: %s", err)
        return "cannot_connect"
    finally:
        await client.close()
    return None


def _normalize_neovolt_entry_ids(
    raw_entry_ids: Any,
    fallback_entry_id: str | None = None,
) -> list[str]:
    """Normalize Neovolt selector values to a list of entry ids."""
    if isinstance(raw_entry_ids, (list, tuple)):
        entry_ids = [entry_id for entry_id in raw_entry_ids if entry_id]
    elif isinstance(raw_entry_ids, str) and raw_entry_ids:
        entry_ids = [raw_entry_ids]
    else:
        entry_ids = []

    if not entry_ids and fallback_entry_id:
        entry_ids = [fallback_entry_id]
    return entry_ids


def _parse_neovolt_capacities_kwh(raw_value: Any, stack_count: int) -> list[float]:
    """Parse optional comma-separated Neovolt stack capacities in selected-entry order."""
    if raw_value in (None, "", []):
        return []
    if isinstance(raw_value, (list, tuple)):
        raw_parts = list(raw_value)
    else:
        raw_parts = [
            part.strip()
            for part in str(raw_value).replace(";", ",").split(",")
            if part.strip()
        ]

    capacities: list[float] = []
    for raw_part in raw_parts:
        raw_capacity = str(raw_part).strip().lower().removesuffix("kwh").strip()
        try:
            capacity = float(raw_capacity)
        except (TypeError, ValueError) as exc:
            raise ValueError("capacity_invalid") from exc
        if capacity <= 0:
            raise ValueError("capacity_must_be_positive")
        capacities.append(capacity)

    if stack_count <= 1 and len(capacities) > 1:
        capacities = [sum(capacities)]
    elif stack_count > 1 and len(capacities) == 1:
        capacities = capacities * stack_count
    return capacities


def _normalize_neovolt_capacities_text(raw_value: Any) -> str:
    """Normalize the user's Neovolt capacity text without changing its meaning."""
    if raw_value in (None, "", []):
        return ""
    if isinstance(raw_value, (list, tuple)):
        raw_parts = [str(part).strip() for part in raw_value if str(part).strip()]
    else:
        raw_parts = [
            part.strip()
            for part in str(raw_value).replace(";", ",").split(",")
            if part.strip()
        ]
    return ", ".join(raw_parts)


def _format_neovolt_capacities_kwh(raw_value: Any) -> str:
    """Format stored Neovolt capacities for the config/options form."""
    if raw_value in (None, "", []):
        return ""
    if not isinstance(raw_value, (list, tuple)):
        return str(raw_value)
    return ", ".join(f"{float(capacity):g}" for capacity in raw_value)


def _stored_wh_to_kwh(value: Any, default_wh: int) -> float:
    """Convert a stored Wh/kWh value to kWh for config flow display."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = float(default_wh)
    return amount / 1000.0 if amount >= 1000 else amount


def _stored_w_to_kw(value: Any, default_w: int) -> float:
    """Convert a stored W/kW value to kW for config flow display."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = float(default_w)
    return amount / 1000.0 if amount > 100 else amount


def _stored_optional_w_to_kw(value: Any) -> float | None:
    """Convert an optional stored W/kW value to kW for config flow display."""
    if value in (None, "", []):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if amount < 0:
        return None
    return amount / 1000.0 if amount > 100 else amount


def _stored_ratio_to_percent(value: Any, default_ratio: float) -> int:
    """Convert a stored 0-1 ratio or 0-100 percent to a clamped whole percent."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = float(default_ratio)
    if amount <= 1:
        amount *= 100
    return max(0, min(100, int(round(amount))))


def _stored_optional_price_to_cents(value: Any) -> float:
    """Convert an optional stored $/kWh price to c/kWh for form display.

    Persisted caps are always major currency units/kWh (the runtime restore
    uses them unchanged), so a cap above $1/kWh must not be shown as cents.
    """
    if value in (None, "", []):
        return 0.0
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(amount) or amount <= 0:
        return 0.0
    return round(amount * 100.0, 6)


def _stored_normalized_price_to_cents(value: Any) -> float:
    """Convert an unambiguously stored $/kWh value to c/kWh."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, amount) * 100.0


def _validate_generic_charger_confirmation_timeout(value: Any) -> float:
    """Validate a finite, bounded charger feedback window before saving it."""
    if isinstance(value, bool):
        raise ValueError("Use a number between 30 and 300 seconds")
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Use a number between 30 and 300 seconds") from exc
    if not 30 <= seconds <= 300:
        raise ValueError("Use a number between 30 and 300 seconds")
    return seconds


def _normalize_optional_entity(value: Any) -> str | None:
    """Return a usable entity id, or None for unset optional entity fields."""
    if not isinstance(value, str):
        return None

    entity_id = value.strip()
    if not entity_id or entity_id.lower() == "none":
        return None
    return entity_id


def _foxess_modbus_entry_options(hass: HomeAssistant) -> list[SelectOptionDict]:
    """Return selectable Nathan Marlor foxess_modbus config entries."""
    return [
        SelectOptionDict(value=entry.entry_id, label=entry.title or entry.entry_id)
        for entry in hass.config_entries.async_entries("foxess_modbus")
    ]


async def _validate_foxess_entity_bridge(
    hass: HomeAssistant,
    entry_id: str,
    entity_prefix: str,
) -> tuple[bool, str | None]:
    """Validate foxess_modbus entity bridge setup."""
    if not entry_id and not entity_prefix:
        return False, "foxess_entity_required"
    try:
        from .inverters.foxess_entity import FoxESSEntityController

        controller = FoxESSEntityController(
            hass,
            foxess_entry_id=entry_id or None,
            entity_prefix=entity_prefix,
        )
        await controller.connect()
        return True, None
    except ValueError as exc:
        _LOGGER.warning("FoxESS entity bridge validation failed: %s", exc)
        return False, "foxess_entity_missing_entities"
    except Exception as exc:
        _LOGGER.error("FoxESS entity bridge setup error: %s", exc)
        return False, "foxess_entity_connect_failed"


def _form_kwh_to_wh(value: Any, default_kwh: float) -> int:
    """Convert a config flow kWh field to Wh for persisted optimizer config."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = default_kwh
    return int(round(amount * 1000))


def _form_kw_to_w(value: Any, default_kw: float) -> int:
    """Convert a config flow kW field to W for persisted optimizer config."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = default_kw
    return int(round(amount * 1000))


def _solplanet_setup_battery_specs(user_input: dict[str, Any]) -> dict[str, int]:
    """Validate explicitly supplied Solplanet ratings in kWh and kW."""
    specs: dict[str, int] = {}
    for key, minimum, maximum in (
        (CONF_OPTIMIZATION_BATTERY_CAPACITY_WH, 1.0, 200.0),
        (CONF_OPTIMIZATION_MAX_CHARGE_W, 0.1, 50.0),
        (CONF_OPTIMIZATION_MAX_DISCHARGE_W, 0.1, 50.0),
    ):
        value = user_input.get(key)
        if isinstance(value, bool):
            raise ValueError(f"Invalid Solplanet battery specification: {key}")
        try:
            amount = float(value)
        except (TypeError, ValueError, OverflowError) as err:
            raise ValueError(f"Invalid Solplanet battery specification: {key}") from err
        if not math.isfinite(amount) or not minimum <= amount <= maximum:
            raise ValueError(f"Invalid Solplanet battery specification: {key}")
        specs[key] = int(round(amount * 1000))
    return specs


def _form_optional_kw_to_w(value: Any) -> int | None:
    """Convert an optional config flow kW field to W, preserving explicit zero."""
    if value in (None, "", []):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if amount < 0:
        return None
    return int(round(amount * 1000))


def _form_optional_cents_to_price(value: Any) -> float | None:
    """Convert optional c/kWh form input to stored $/kWh.

    The field is labelled c/kWh, so every value is cents: 1 means 1 c/kWh,
    never $1/kWh.
    """
    if value in (None, "", []):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(amount) or amount <= 0:
        return None
    return round(amount / 100.0, 8)


def _form_nonnegative_cents_to_price(value: Any) -> float:
    """Convert a required c/kWh field to normalized stored $/kWh."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, amount) / 100.0


def _form_percent_to_ratio(value: Any, default_ratio: float) -> float:
    """Convert a config flow percent field to a stored 0-1 ratio."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        amount = default_ratio * 100
    return max(0.0, min(1.0, amount / 100.0))


def _default_optimizer_specs_for(battery_system: str) -> tuple[int, int, int]:
    capacity_wh = BATTERY_CAPACITY_DEFAULTS.get(
        battery_system,
        BATTERY_CAPACITY_DEFAULTS[BATTERY_SYSTEM_TESLA],
    )
    power_w = BATTERY_POWER_DEFAULTS.get(
        battery_system,
        BATTERY_POWER_DEFAULTS[BATTERY_SYSTEM_TESLA],
    )
    return capacity_wh, power_w, power_w


def _optimization_provider_options_for_battery(
    battery_system: str | None,
) -> dict[str, str]:
    """Return native and Smart Optimization labels for a battery system."""
    if battery_system == BATTERY_SYSTEM_CUSTOM:
        return {
            OPT_PROVIDER_POWERSYNC: "Smart Optimization planner (monitoring mode)",
        }
    native_name = OPTIMIZATION_PROVIDER_NATIVE_NAMES.get(
        battery_system or BATTERY_SYSTEM_TESLA,
        "Battery",
    )
    return {
        OPT_PROVIDER_NATIVE: f"{native_name} built-in optimization",
        OPT_PROVIDER_POWERSYNC: "Smart Optimization (Built-in LP)",
    }


async def validate_amber_token(hass: HomeAssistant, api_token: str) -> dict[str, Any]:
    """Validate the Amber API token."""
    session = async_get_clientsession(hass)
    headers = {"Authorization": f"Bearer {api_token}"}

    try:
        async with session.get(
            f"{AMBER_API_BASE_URL}/sites",
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status == 200:
                sites = await response.json()
                if sites and len(sites) > 0:
                    return {
                        "success": True,
                        "sites": sites,
                    }
                else:
                    return {"success": False, "error": "no_sites"}
            elif response.status == 401:
                return {"success": False, "error": "invalid_auth"}
            else:
                return {"success": False, "error": "cannot_connect"}
    except aiohttp.ClientError:
        return {"success": False, "error": "cannot_connect"}
    except Exception as err:
        _LOGGER.exception("Unexpected error validating Amber token: %s", err)
        return {"success": False, "error": "unknown"}


async def validate_flow_power_api_key(
    hass: HomeAssistant,
    api_key: str,
    region: str = "NSW1",
) -> dict[str, Any]:
    """Validate Flow Power KWatch API key and return residential sites when available."""
    if not api_key:
        return {"success": False, "error": "invalid_api_key"}

    site_lookup_error: str | None = None
    try:
        from .flow_power_api import FlowPowerAPIClient, FlowPowerAPIError

        client = FlowPowerAPIClient(api_key, async_get_clientsession(hass))
        sites = await client.get_residential_sites()
    except FlowPowerAPIError as err:
        if str(err) == "invalid_api_key":
            return {"success": False, "error": "invalid_api_key"}
        site_lookup_error = str(err)
        sites = []
    except aiohttp.ClientError:
        site_lookup_error = "cannot_connect"
        sites = []
    except Exception as err:
        _LOGGER.exception("Flow Power API validation failed: %s", err)
        site_lookup_error = "cannot_connect"
        sites = []

    if sites:
        return {"success": True, "sites": sites}

    api_region = FLOW_POWER_KWATCH_REGIONS.get(region, str(region).lower())
    try:
        dispatch = await client.dispatch5mins(api_region, period=60)
        forecast = await client.predispatch30mins(api_region, period=1)
    except FlowPowerAPIError as err:
        if str(err) == "invalid_api_key":
            return {"success": False, "error": "invalid_api_key"}
        return {"success": False, "error": "cannot_connect"}
    except aiohttp.ClientError:
        return {"success": False, "error": "cannot_connect"}
    except Exception as err:
        _LOGGER.exception("Flow Power API price validation failed: %s", err)
        return {"success": False, "error": "cannot_connect"}

    if dispatch and forecast:
        return {
            "success": True,
            "sites": [],
            "site_lookup_error": site_lookup_error or "no_sites",
        }
    return {"success": False, "error": "cannot_connect" if site_lookup_error else "no_sites"}


def _should_collect_flow_power_api_key(
    price_source: str,
    update_requested: bool,
    stored_api_key: str | None,
) -> bool:
    """Return whether the options flow should show Flow Power API key entry."""
    return bool(update_requested) or (
        price_source == "kwatch" and not stored_api_key
    )


def _preferred_amber_site_id(
    sites: list[dict[str, Any]],
    preferred_site_id: str | None = None,
) -> str | None:
    """Return a valid Amber site, preferring an active site for new selections."""
    valid_sites = [site for site in sites if site.get("id")]
    valid_ids = {str(site["id"]) for site in valid_sites}
    if preferred_site_id is not None and str(preferred_site_id) in valid_ids:
        return str(preferred_site_id)
    for site in valid_sites:
        if str(site.get("status", "")).lower() == "active":
            return str(site["id"])
    return str(valid_sites[0]["id"]) if valid_sites else None


def _validated_amber_site_id(
    sites: list[dict[str, Any]],
    submitted_site_id: str | None,
) -> str | None:
    """Return a submitted Amber site only when it belongs to the validated token."""
    if submitted_site_id is None:
        return None
    resolved_site_id = _preferred_amber_site_id(sites, submitted_site_id)
    return (
        resolved_site_id
        if resolved_site_id == str(submitted_site_id)
        else None
    )


def _pending_amber_site_required(
    sites: list[dict[str, Any]],
    pending_token: str | None,
    pending_site_id: str | None,
) -> bool:
    """Return whether a replacement token still needs a validated site choice."""
    return bool(
        pending_token
        and sites
        and _validated_amber_site_id(sites, pending_site_id) is None
    )


def _flow_power_site_label(site: dict[str, Any]) -> str:
    """Return a display label for a Flow Power site."""
    nmi = site.get("nmi", "")
    tariff = site.get("networkTariff")
    return f"{nmi} — {tariff}" if tariff else str(nmi)


async def _prefill_flow_power_network_tariff(
    hass: HomeAssistant,
    flow_data: dict[str, Any],
    site: dict[str, Any] | None,
) -> None:
    """Prefill Flow Power network tariff from KWatch site metadata when unset."""
    if not site:
        return
    network_tariff = site.get("networkTariff")
    if network_tariff:
        flow_data[CONF_FLOWPOWER_NETWORK_TARIFF] = network_tariff
    if flow_data.get(CONF_FP_NETWORK) or flow_data.get(CONF_FP_TARIFF_CODE):
        return
    if not network_tariff:
        return

    wanted_codes = [
        part.strip()
        for part in str(network_tariff).replace(";", ",").split(",")
        if part.strip()
    ]
    if not wanted_codes:
        return

    from .tariff_utils import get_tariff_codes_for_network

    region = flow_data.get(CONF_FLOW_POWER_STATE, "NSW1")
    for network_name in REGION_NETWORKS.get(region, []):
        codes = await hass.async_add_executor_job(
            get_tariff_codes_for_network,
            network_name,
        )
        for wanted in wanted_codes:
            if wanted in codes:
                api_name = NETWORK_API_NAME.get(network_name, network_name.lower())
                flow_data[CONF_FP_NETWORK] = network_name
                flow_data[CONF_FP_TARIFF_CODE] = wanted
                flow_data[CONF_NETWORK_DISTRIBUTOR] = api_name
                flow_data[CONF_NETWORK_TARIFF_CODE] = wanted
                return


async def validate_localvolts_credentials(
    hass: HomeAssistant, api_key: str, partner_id: str, nmi: str
) -> dict[str, Any]:
    """Validate Localvolts API credentials by fetching current interval."""
    from .localvolts_api import LocalvoltsClient

    session = async_get_clientsession(hass)
    client = LocalvoltsClient(session, api_key, partner_id)
    try:
        return await client.validate_credentials(nmi)
    except Exception:
        return {"success": False, "error": "cannot_connect"}


async def validate_teslemetry_token(
    hass: HomeAssistant, api_token: str
) -> dict[str, Any]:
    """Validate the Teslemetry API token and get sites."""
    session = async_get_clientsession(hass)
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }

    try:
        async with session.get(
            f"{TESLEMETRY_API_BASE_URL}/api/1/products",
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            if response.status == 200:
                data = await response.json()
                products = data.get("response", [])

                # Filter for energy sites
                energy_sites = [p for p in products if "energy_site_id" in p]

                if energy_sites:
                    return {
                        "success": True,
                        "sites": energy_sites,
                    }
                else:
                    return {"success": False, "error": "no_energy_sites"}
            elif response.status == 401:
                return {"success": False, "error": "invalid_auth"}
            else:
                error_text = await response.text()
                _LOGGER.error(
                    "Teslemetry API error %s: %s", response.status, error_text[:200]
                )
                return {"success": False, "error": "cannot_connect"}
    except aiohttp.ClientError as err:
        _LOGGER.exception("Error connecting to Teslemetry API: %s", err)
        return {"success": False, "error": "cannot_connect"}
    except Exception as err:
        _LOGGER.exception("Unexpected error validating Teslemetry token: %s", err)
        return {"success": False, "error": "unknown"}


async def _validate_fleet_api_token_at(
    hass: HomeAssistant, api_token: str, base_url: str
) -> dict[str, Any]:
    """Validate a Fleet API token against a specific base URL."""
    session = async_get_clientsession(hass)
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    async with session.get(
        f"{base_url}/api/1/products",
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=30),
    ) as response:
        if response.status == 200:
            data = await response.json()
            products = data.get("response", [])
            energy_sites = [p for p in products if "energy_site_id" in p]
            if energy_sites:
                return {"success": True, "sites": energy_sites, "base_url": base_url}
            return {"success": False, "error": "no_energy_sites"}
        if response.status == 401:
            return {"success": False, "error": "invalid_auth"}
        if response.status == 421:
            error_text = await response.text()
            return {"success": False, "error": "out_of_region", "error_text": error_text}
        error_text = await response.text()
        _LOGGER.error("Fleet API error %s: %s", response.status, error_text[:200])
        return {"success": False, "error": "cannot_connect"}


async def validate_fleet_api_token(
    hass: HomeAssistant, api_token: str
) -> dict[str, Any]:
    """Validate the Fleet API token and get sites.

    On a 421 "user out of region" response, Tesla returns the correct regional
    base URL in the error body.  We parse it out and retry automatically so EU
    and AP users don't hit a dead end during setup.
    """
    try:
        result = await _validate_fleet_api_token_at(hass, api_token, FLEET_API_BASE_URL)
        if result.get("error") == "out_of_region":
            import re
            error_text = result.get("error_text", "")
            match = re.search(r"use base URL:\s*(https://[^\s,]+)", error_text)
            if match:
                regional_url = match.group(1).rstrip("/")
                _LOGGER.info(
                    "Fleet API 421 — retrying with regional endpoint: %s", regional_url
                )
                return await _validate_fleet_api_token_at(hass, api_token, regional_url)
            _LOGGER.error("Fleet API 421 but could not parse regional URL from: %s", error_text[:300])
            return {"success": False, "error": "cannot_connect"}
        return result
    except aiohttp.ClientError as err:
        _LOGGER.exception("Error connecting to Fleet API: %s", err)
        return {"success": False, "error": "cannot_connect"}
    except Exception as err:
        _LOGGER.exception("Unexpected error validating Fleet API token: %s", err)
        return {"success": False, "error": "unknown"}


async def validate_powersync_token(
    hass: HomeAssistant, api_token: str
) -> dict[str, Any]:
    """Validate a PowerSync.cc proxy token and fetch the user's energy sites.

    PowerSync tokens look like `psync_<43 base64url chars>`. They authenticate
    against the PowerSync.cc cloud proxy which forwards to Tesla's Fleet API
    on the user's behalf, handling OAuth refresh transparently.
    """
    if not api_token or not api_token.startswith("psync_"):
        return {"success": False, "error": "invalid_token_format"}

    session = async_get_clientsession(hass)
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }

    try:
        async with session.get(
            f"{POWERSYNC_API_BASE_URL}/api/1/products",
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            if response.status == 200:
                data = await response.json()
                products = data.get("response", [])

                energy_sites = [p for p in products if "energy_site_id" in p]

                if energy_sites:
                    return {"success": True, "sites": energy_sites}
                return {"success": False, "error": "no_energy_sites"}
            if response.status == 401:
                return {"success": False, "error": "invalid_auth"}
            error_text = await response.text()
            _LOGGER.error(
                "PowerSync proxy error %s: %s", response.status, error_text[:200]
            )
            return {"success": False, "error": "cannot_connect"}
    except aiohttp.ClientError as err:
        _LOGGER.exception("Error connecting to PowerSync proxy: %s", err)
        return {"success": False, "error": "cannot_connect"}
    except Exception as err:
        _LOGGER.exception("Unexpected error validating PowerSync token: %s", err)
        return {"success": False, "error": "unknown"}


def _detect_tesla_ev_integrations(hass: HomeAssistant) -> dict[str, bool]:
    """Detect whether the Tesla Fleet and Teslemetry HA integrations are loaded.

    Returns a dict like ``{"tesla_fleet": True, "teslemetry": False}`` so the
    config flow can label EV provider options with their detection status.
    """
    result = {"tesla_fleet": False, "teslemetry": False}
    for integration in ("tesla_fleet", "teslemetry"):
        for entry in hass.config_entries.async_entries(integration):
            if entry.state == ConfigEntryState.LOADED:
                result[integration] = True
                break
    return result


def _build_tesla_ev_provider_choices(hass: HomeAssistant) -> dict[str, str]:
    """Build the Tesla EV API provider dropdown options with detection annotations."""
    detected = _detect_tesla_ev_integrations(hass)
    fleet_label = "Tesla Fleet API"
    if detected["tesla_fleet"]:
        fleet_label += " — detected in Home Assistant"
    else:
        fleet_label += " — requires Tesla Fleet integration (not installed)"

    teslemetry_label = "Teslemetry (~$4/month)"
    if detected["teslemetry"]:
        teslemetry_label += " — detected in Home Assistant"
    else:
        teslemetry_label += " — will ask for API token"

    return {
        TESLA_EV_API_PROVIDER_NONE: "None — BLE/OCPP, Powerwall only",
        TESLA_EV_API_PROVIDER_FLEET_API: fleet_label,
        TESLA_EV_API_PROVIDER_TESLEMETRY: teslemetry_label,
    }


async def validate_sigenergy_credentials(
    hass: HomeAssistant,
    username: str,
    pass_enc: str,
    device_id: str,
    cloud_region: str = DEFAULT_SIGENERGY_CLOUD_REGION,
) -> dict[str, Any]:
    """Validate Sigenergy credentials and get stations list."""
    from .sigenergy_api import SigenergyAPIClient

    try:
        session = async_get_clientsession(hass)
        client = SigenergyAPIClient(
            username=username,
            pass_enc=pass_enc,
            device_id=device_id,
            cloud_region=cloud_region,
            session=session,
        )

        # Authenticate
        auth_result = await client.authenticate()
        if "error" in auth_result:
            _LOGGER.error(f"Sigenergy auth failed: {auth_result['error']}")
            return {"success": False, "error": "invalid_auth"}

        # Authentication succeeded - save tokens
        result = {
            "success": True,
            "auth_success": True,
            "access_token": auth_result.get("access_token"),
            "refresh_token": auth_result.get("refresh_token"),
            "expires_at": auth_result.get("expires_at"),
        }

        # Try to get stations (may fail with 404 on some accounts)
        stations_result = await client.get_stations()
        if "error" in stations_result:
            _LOGGER.warning(
                f"Sigenergy get stations failed: {stations_result['error']} - manual station ID required"
            )
            result["stations"] = []
            result["stations_error"] = stations_result["error"]
        else:
            stations = stations_result.get("stations", [])
            result["stations"] = stations

        return result

    except Exception as err:
        _LOGGER.exception("Unexpected error validating Sigenergy credentials: %s", err)
        return {"success": False, "error": "unknown"}


def sungrow_native_schema(current: dict[str, Any]) -> dict:
    """Extra endpoint fields, used only by the explicit native-control choice."""
    return {
        vol.Optional(CONF_SUNGROW_IHOMEMANAGER_HOST,
                     default=current.get(CONF_SUNGROW_IHOMEMANAGER_HOST, "")):
            TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
        vol.Optional(CONF_SUNGROW_IHOMEMANAGER_PORT,
                     default=current.get(CONF_SUNGROW_IHOMEMANAGER_PORT, 503)):
            NumberSelector(NumberSelectorConfig(min=503, max=504, step=1, mode=NumberSelectorMode.BOX)),
    }


async def validate_sungrow_native_connection(hass, values, *, check_inverter=True):
    """Validate a native route using read-only probes; never take over EMS."""
    from .sungrow_ihomemanager_config import native_connection_settings
    from .inverters.sungrow_ihomemanager import SungrowIHomeManagerController
    try:
        settings = native_connection_settings(values)
    except (TypeError, ValueError):
        return "sungrow_native_endpoints_required"
    if check_inverter:
        result = await test_sungrow_connection(
            hass, values[CONF_SUNGROW_HOST], values.get(CONF_SUNGROW_PORT, 502),
            values.get(CONF_SUNGROW_SLAVE_ID, 1),
        )
        if not result.get("success"):
            return "sungrow_inverter_cannot_connect"
    try:
        snapshot = await SungrowIHomeManagerController(
            settings[CONF_SUNGROW_IHOMEMANAGER_HOST], settings[CONF_SUNGROW_IHOMEMANAGER_PORT],
        ).read_snapshot()
        if not snapshot.supports_dispatch:
            return "sungrow_native_protocol_unsupported"
    except Exception:
        return "sungrow_native_cannot_connect"
    return None


async def test_sungrow_connection(
    hass: HomeAssistant,
    host: str,
    port: int = 502,
    slave_id: int = 1,
) -> dict[str, Any]:
    """Test Sungrow Modbus connection by reading battery SOC."""
    from .inverters.sungrow_sh import SungrowSHController

    try:
        controller = SungrowSHController(host=host, port=port, slave_id=slave_id)
        controller.TIMEOUT_SECONDS = 3.0
        async with controller:
            # The setup test only needs a core battery block read. Some
            # Sungrow/WiNet firmware times out on optional load/export
            # registers, which should not block creating the entry.
            data = await controller.get_setup_battery_data()
            if data and "battery_soc" in data:
                soc = data.get("battery_soc", 0)
                soh = data.get("battery_soh", 0)
                # Reject garbage Modbus reads (0xFFFF = 6553.5%)
                # Often caused by another integration holding the Modbus port
                if soc > 100 or soh > 100:
                    _LOGGER.warning(
                        "Sungrow connection test returned invalid SOC=%.1f%% SOH=%.1f%% "
                        "(possible Modbus conflict — check for other integrations using port %d)",
                        soc,
                        soh,
                        port,
                    )
                    return {"success": False, "error": "modbus_conflict"}
                return {
                    "success": True,
                    "battery_soc": soc,
                    "battery_soh": soh,
                }
            else:
                return {"success": False, "error": "cannot_connect"}
    except Exception as err:
        _LOGGER.error("Sungrow connection test failed: %s", err)
        return {"success": False, "error": "cannot_connect"}


async def test_foxess_connection(
    hass: HomeAssistant,
    host: str,
    port: int = 502,
    slave_id: int = 247,
    connection_type: str = "tcp",
    serial_port: str | None = None,
    baudrate: int = 9600,
) -> dict[str, Any]:
    """Test FoxESS Modbus connection by detecting model and reading battery SOC."""
    from .inverters.foxess import FoxESSController

    try:
        controller = FoxESSController(
            host=host,
            port=port,
            slave_id=slave_id,
            connection_type=connection_type,
            serial_port=serial_port,
            baudrate=baudrate,
        )
        async with controller:
            # Auto-detect model family
            model_family = await controller.detect_model()

            # Try to read battery SOC
            data = await controller.get_battery_data()
            if data and "battery_soc" in data:
                return {
                    "success": True,
                    "battery_soc": data.get("battery_soc"),
                    "model_family": model_family.value,
                }
            else:
                return {"success": False, "error": "cannot_connect"}
    except Exception as err:
        _LOGGER.error("FoxESS connection test failed: %s", err)
        return {"success": False, "error": "cannot_connect"}


async def test_goodwe_connection(
    hass: HomeAssistant,
    host: str,
    port: int = 8899,
) -> dict[str, Any]:
    """Test GoodWe connection and return inverter info."""
    import goodwe

    try:
        inverter = await goodwe.connect(host=host, port=port, timeout=5, retries=2)
        await inverter.read_device_info()
        # Check if battery-capable (ET/ES family has set_ongrid_battery_dod)
        has_battery = hasattr(inverter, "set_ongrid_battery_dod")
        return {
            "success": True,
            "model_name": inverter.model_name,
            "serial_number": inverter.serial_number,
            "rated_power": inverter.rated_power,
            "has_battery": has_battery,
        }
    except Exception as err:
        _LOGGER.error("GoodWe connection test failed: %s", err)
        return {"success": False, "error": str(err)}


def validate_goodwe_ems_entity_prefix(
    hass: HomeAssistant,
    prefix: str | None,
) -> str | None:
    """Validate optional GoodWe EMS relay entities from the HA GoodWe integration."""
    if not prefix:
        return None

    prefix = prefix.strip()
    if not prefix:
        return None

    required_entities = (
        f"select.{prefix}_ems_mode",
        f"number.{prefix}_ems_power_limit",
    )
    missing = [
        entity_id
        for entity_id in required_entities
        if hass.states.get(entity_id) is None
    ]
    if missing:
        _LOGGER.warning(
            "GoodWe EMS entity prefix '%s' is missing required entities: %s",
            prefix,
            ", ".join(missing),
        )
        return "goodwe_ems_entities_missing"

    return None


async def resolve_goodwe_entity_telemetry_prefix(
    hass: HomeAssistant,
    prefix: str | None,
) -> str:
    """Return a validated GoodWe telemetry entity prefix, or empty string."""
    from .inverters.goodwe_entity import GoodWeEntityTelemetryController

    controller = GoodWeEntityTelemetryController(hass, entity_prefix=prefix or "")
    try:
        await controller.connect()
        return controller.entity_prefix
    except Exception as err:
        _LOGGER.debug("GoodWe entity telemetry validation failed: %s", err)
        return ""


def _goodwe_ems_prefix_exists(hass: HomeAssistant, prefix: str) -> bool:
    """Return whether a GoodWe EMS prefix has the required HA entity pair."""
    return (
        hass.states.get(f"select.{prefix}_ems_mode") is not None
        and hass.states.get(f"number.{prefix}_ems_power_limit") is not None
    )


def _goodwe_ems_prefix_candidates(hass: HomeAssistant) -> list[str]:
    """Return GoodWe EMS prefixes with both required HA entities loaded."""
    try:
        mode_entity_ids = hass.states.async_entity_ids("select")
    except TypeError:
        mode_entity_ids = [
            entity_id
            for entity_id in hass.states.async_entity_ids()
            if entity_id.startswith("select.")
        ]

    candidates: list[str] = []
    for entity_id in mode_entity_ids:
        if not entity_id.startswith("select.") or not entity_id.endswith("_ems_mode"):
            continue
        prefix = entity_id.removeprefix("select.").removesuffix("_ems_mode")
        if hass.states.get(f"number.{prefix}_ems_power_limit") is not None:
            candidates.append(prefix)

    return sorted(set(candidates))


def resolve_goodwe_ems_entity_prefix(
    hass: HomeAssistant,
    prefix: str | None,
) -> str:
    """Resolve a typed GoodWe EMS prefix, auto-detecting when needed."""
    typed_prefix = (prefix or "").strip()
    if typed_prefix and _goodwe_ems_prefix_exists(hass, typed_prefix):
        return typed_prefix

    candidates = _goodwe_ems_prefix_candidates(hass)
    if typed_prefix in candidates:
        return typed_prefix
    if "goodwe" in candidates:
        return "goodwe"
    if len(candidates) == 1:
        return candidates[0]

    return typed_prefix


async def validate_goodwe_ha_profile(
    hass: HomeAssistant,
    inferred_prefix: str,
) -> tuple[str, str | None]:
    """Return the EMS prefix and any error for the GoodWe HA-entity profile."""
    ems_prefix = resolve_goodwe_ems_entity_prefix(hass, inferred_prefix)
    if not ems_prefix or not _goodwe_ems_prefix_exists(hass, ems_prefix):
        return "", "goodwe_ems_entities_missing"
    # GoodWe sensors may have no shared prefix. Validation then reports the hint
    # it was given, so an empty hint would look like a failure.
    if not await resolve_goodwe_entity_telemetry_prefix(
        hass, inferred_prefix or ems_prefix
    ):
        return "", "battery_integration_missing_telemetry"
    return ems_prefix, None


def resolve_goodwe_ems_control_mode(mode: str | None, prefix: str | None) -> str:
    """Return the GoodWe EMS control mode, preserving legacy prefix configs."""
    if mode in (GOODWE_EMS_CONTROL_DIRECT, GOODWE_EMS_CONTROL_ENTITY):
        return mode
    return (
        GOODWE_EMS_CONTROL_ENTITY
        if (prefix or "").strip()
        else GOODWE_EMS_CONTROL_DIRECT
    )


def resolve_goodwe_ems_control_mode_for_protocol(
    hass: HomeAssistant,
    mode: str | None,
    prefix: str | None,
    protocol: str | None,
) -> str:
    """Prefer EMS entity control for GoodWe TCP setups when entities exist."""
    resolved_mode = resolve_goodwe_ems_control_mode(mode, prefix)
    if (
        resolved_mode == GOODWE_EMS_CONTROL_DIRECT
        and protocol == "tcp"
        # Resolving echoes an unmatched typed prefix, so check the entities.
        and _goodwe_ems_prefix_exists(
            hass, resolve_goodwe_ems_entity_prefix(hass, prefix)
        )
    ):
        return GOODWE_EMS_CONTROL_ENTITY
    return resolved_mode


def validate_goodwe_ems_control_mode(
    hass: HomeAssistant,
    mode: str | None,
    prefix: str | None,
) -> str | None:
    """Validate the selected GoodWe EMS command path."""
    mode = resolve_goodwe_ems_control_mode(mode, prefix)
    if mode == GOODWE_EMS_CONTROL_DIRECT:
        return None
    if not (prefix or "").strip():
        return "goodwe_ems_prefix_required"
    return validate_goodwe_ems_entity_prefix(hass, prefix)


def goodwe_ems_control_options() -> list[SelectOptionDict]:
    """Return labels for the GoodWe EMS command-path selector."""
    return [
        SelectOptionDict(
            value=GOODWE_EMS_CONTROL_DIRECT,
            label="Direct IP control",
        ),
        SelectOptionDict(
            value=GOODWE_EMS_CONTROL_ENTITY,
            label="Home Assistant entity control",
        ),
    ]


def goodwe_site_solar_schema(current: Any = None) -> dict[Any, Any]:
    """Return the optional whole-site solar sensor field for GoodWe forms.

    The stored sensor is shown as a *suggested value*, not a validation
    default: Home Assistant validates submitted data before the step runs, so a
    ``default=`` would refill an omitted (cleared) field with the old entity and
    the sensor could never be removed.  An omitted field therefore means
    "no whole-site sensor".
    """
    stored = str(current or "").strip()
    key = (
        vol.Optional(
            CONF_CUSTOM_SOLAR_POWER_ENTITY,
            description={"suggested_value": stored},
        )
        if stored
        else vol.Optional(CONF_CUSTOM_SOLAR_POWER_ENTITY)
    )
    return {key: EntitySelector(EntitySelectorConfig(domain="sensor"))}


def resolve_goodwe_port(protocol: str, port: int | None) -> int:
    """Resolve GoodWe port defaults when the user switches protocol."""
    if protocol == "tcp" and (port is None or port == DEFAULT_GOODWE_PORT_UDP):
        return DEFAULT_GOODWE_PORT_TCP
    if protocol == "udp" and port is None:
        return DEFAULT_GOODWE_PORT_UDP
    return port if port is not None else DEFAULT_GOODWE_PORT_UDP




def _octopus_source_fields(hass, current):
    """Offer explicit upstream meter binding when the integration is loaded."""
    from .octopus_bridge import meter_options
    fields = {}
    for key, export in (("octopus_import_meter", False), ("octopus_export_meter", True)):
        choices = meter_options(hass, export)
        if choices:
            if current.get(key) and current[key] not in {choice["value"] for choice in choices}:
                choices.append({"value": current[key], "label": "Previously selected meter (unavailable)"})
            marker = vol.Optional(key, default=current[key]) if current.get(key) else vol.Optional(key)
            fields[marker] = SelectSelector(SelectSelectorConfig(options=choices, mode=SelectSelectorMode.DROPDOWN))
    return fields


class PowerSyncConfigFlow(AmberSetupMixin, config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for PowerSync."""

    async def async_step_amber_smartshift(self, user_input=None):
        return await AmberSetupMixin.async_step_amber_smartshift(self, user_input)

    async def async_step_amber_smartshift_reauth(self, user_input=None):
        return await AmberSetupMixin.async_step_amber_smartshift_reauth(self, user_input)

    VERSION = 11

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._amber_data: dict[str, Any] = {}
        self._amber_sites: list[dict[str, Any]] = []
        self._teslemetry_data: dict[str, Any] = {}
        self._powersync_client_instance_id = uuid4().hex
        self._tesla_sites: list[dict[str, Any]] = []
        self._site_data: dict[str, Any] = {}
        self._tesla_fleet_available: bool = False
        self._tesla_fleet_token: str | None = None
        self._selected_provider: str | None = None
        self._reauth_entry: ConfigEntry | None = None
        # Battery system selection
        self._selected_battery_system: str = BATTERY_SYSTEM_TESLA
        self._sigenergy_data: dict[str, Any] = {}
        self._sigenergy_stations: list[dict[str, Any]] = []
        self._sungrow_data: dict[str, Any] = {}  # Sungrow Modbus configuration
        self._foxess_data: dict[str, Any] = {}  # FoxESS Modbus configuration
        self._goodwe_data: dict[str, Any] = {}  # GoodWe configuration
        self._neovolt_data: dict[str, Any] = {}  # Neovolt bridge configuration
        self._solaredge_data: dict[str, Any] = {}  # SolarEdge curtailment configuration
        self._battery_profile_data: dict[str, Any] = {}
        self._aemo_only_mode: bool = False  # True if using AEMO spike only (no Amber)
        self._aemo_data: dict[str, Any] = {}
        self._agl_data: dict[str, Any] = {}
        self._globird_data: dict[str, Any] = {}
        self._covau_data: dict[str, Any] = {}
        self._flow_power_data: dict[str, Any] = {}
        self._flow_power_sites: list[dict[str, Any]] = []
        self._flow_power_main_options: dict[str, Any] = {}
        self._octopus_data: dict[str, Any] = {}  # Octopus Energy UK configuration
        self._localvolts_data: dict[str, Any] = {}  # Localvolts configuration
        self._tesla_electric_data: dict[str, Any] = {}  # Tesla Electric plan
        self._epex_data: dict[str, Any] = {}  # EPEX Day-Ahead (EU) configuration
        self._selected_electricity_provider: str = "amber"
        self._custom_tariff_data: dict[
            str, Any
        ] = {}  # Custom tariff for non-Amber users
        # Optimization provider selection (for Tesla/Sigenergy)
        self._optimization_provider: str = OPT_PROVIDER_NATIVE
        self._ml_options: dict[str, Any] = {}  # Smart Optimization options

    def _currency(self) -> str:
        """Return the currency for the currently selected provider."""
        return currency_for_provider(self._selected_electricity_provider, self.hass)

    def _selector_unit(self, unit_kind: str = "minor_rate") -> str:
        """Return a provider-aware unit label for setup selectors."""
        return selector_unit_for_provider(
            self._selected_electricity_provider,
            self.hass,
            unit_kind,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step - choose battery system first."""
        # Check if already configured
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        # Electricity provider selection is the first step
        return await self.async_step_provider_selection()

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Handle reauthentication when the stored token is no longer valid.

        Triggered by ConfigEntryAuthFailed from the coordinator. We jump
        straight to the relevant token entry step based on which provider
        the user originally configured.
        """
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the reauth flow for the configured Tesla provider."""
        if self._reauth_entry is None:
            return self.async_abort(reason="reauth_failed")

        if self._reauth_entry.options.get(CONF_BATTERY_SYSTEM, self._reauth_entry.data.get(CONF_BATTERY_SYSTEM)) == "amber_smartshift":
            return await self.async_step_amber_smartshift_reauth()

        provider = self._reauth_entry.data.get(
            CONF_TESLA_API_PROVIDER, TESLA_PROVIDER_TESLEMETRY
        )

        # Route to the right token entry step based on the existing provider
        if provider == TESLA_PROVIDER_POWERSYNC:
            return await self.async_step_powersync_reauth()
        if provider == TESLA_PROVIDER_TESLEMETRY:
            return await self.async_step_teslemetry_reauth()
        # Fleet API uses the existing tesla_fleet integration's tokens — no
        # token entry needed; abort and let the user fix tesla_fleet directly
        return self.async_abort(reason="reauth_fleet_api_use_tesla_fleet")

    async def async_step_powersync_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Re-enter a PowerSync token after the existing one was invalidated."""
        errors: dict[str, str] = {}

        if user_input is not None and self._reauth_entry is not None:
            powersync_token = user_input.get(CONF_TESLEMETRY_API_TOKEN, "").strip()
            if not powersync_token:
                errors["base"] = "no_token_provided"
            else:
                validation_result = await validate_powersync_token(
                    self.hass, powersync_token
                )
                if validation_result["success"]:
                    new_data = {
                        **self._reauth_entry.data,
                        CONF_TESLEMETRY_API_TOKEN: powersync_token,
                        CONF_TESLA_API_PROVIDER: TESLA_PROVIDER_POWERSYNC,
                        CONF_POWERSYNC_CLIENT_INSTANCE_ID: (
                            self._reauth_entry.data.get(
                                CONF_POWERSYNC_CLIENT_INSTANCE_ID
                            )
                            or self._reauth_entry.entry_id
                        ),
                    }
                    self.hass.config_entries.async_update_entry(
                        self._reauth_entry, data=new_data
                    )
                    await self.hass.config_entries.async_reload(
                        self._reauth_entry.entry_id
                    )
                    return self.async_abort(reason="reauth_successful")
                errors["base"] = validation_result.get("error", "unknown")

        return self.async_show_form(
            step_id="powersync_reauth",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_TESLEMETRY_API_TOKEN): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "auth_url": powersync_auth_start_url(
                    self._reauth_entry.data.get(
                        CONF_POWERSYNC_CLIENT_INSTANCE_ID
                    )
                    or self._reauth_entry.entry_id
                ),
            },
        )

    async def async_step_teslemetry_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Re-enter a Teslemetry token after the existing one was invalidated."""
        errors: dict[str, str] = {}

        if user_input is not None and self._reauth_entry is not None:
            teslemetry_token = user_input.get(CONF_TESLEMETRY_API_TOKEN, "").strip()
            if not teslemetry_token:
                errors["base"] = "no_token_provided"
            else:
                validation_result = await validate_teslemetry_token(
                    self.hass, teslemetry_token
                )
                if validation_result["success"]:
                    new_data = {
                        **self._reauth_entry.data,
                        CONF_TESLEMETRY_API_TOKEN: teslemetry_token,
                        CONF_TESLA_API_PROVIDER: TESLA_PROVIDER_TESLEMETRY,
                    }
                    self.hass.config_entries.async_update_entry(
                        self._reauth_entry, data=new_data
                    )
                    await self.hass.config_entries.async_reload(
                        self._reauth_entry.entry_id
                    )
                    return self.async_abort(reason="reauth_successful")
                errors["base"] = validation_result.get("error", "unknown")

        return self.async_show_form(
            step_id="teslemetry_reauth",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_TESLEMETRY_API_TOKEN): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_provider_selection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle provider selection - first step in setup."""
        if user_input is not None:
            provider = user_input.get(CONF_ELECTRICITY_PROVIDER, "amber")
            self._selected_electricity_provider = provider

            if provider == "amber":
                # Amber: Need Amber API token
                self._aemo_only_mode = False
                return await self.async_step_amber()
            elif provider == "flow_power":
                # Flow Power: Configure region and price source first
                self._aemo_only_mode = False
                return await self.async_step_flow_power_setup()
            elif provider == "agl":
                # AGL Battery Rewards: address-specific import tariff plus a
                # fixed daily evening export window.
                self._aemo_only_mode = False
                self._amber_data = {}
                self._aemo_data = {CONF_AEMO_SPIKE_ENABLED: False}
                return await self.async_step_agl()
            elif provider in ("globird", "aemo_vpp"):
                # Globird/AEMO VPP: AEMO spike only mode (static tariff)
                self._aemo_only_mode = True
                self._amber_data = {}
                if provider == "globird":
                    return await self.async_step_globird_plan()
                return await self.async_step_aemo_config()
            elif provider == "covau":
                self._aemo_only_mode = False
                self._amber_data = {}
                self._aemo_data = {CONF_AEMO_SPIKE_ENABLED: False}
                return await self.async_step_covau_postcode()
            elif provider == "localvolts":
                # Localvolts: Real-time wholesale pricing (Australia)
                self._aemo_only_mode = False
                self._amber_data = {}
                return await self.async_step_localvolts()
            elif provider == tesla_electric.PROVIDER:
                # Tesla Electric: fixed TOU import, wholesale-linked export
                self._aemo_only_mode = False
                self._amber_data = {}
                return await self.async_step_tesla_electric()
            elif provider == "octopus":
                # Octopus Energy UK: Dynamic pricing
                self._aemo_only_mode = False
                self._amber_data = {}  # No Amber API needed
                return await self.async_step_octopus()
            elif provider == "epex":
                # EPEX Day-Ahead: European dynamic pricing
                self._aemo_only_mode = False
                self._amber_data = {}
                return await self.async_step_epex()
            elif provider == "nz":
                # New Zealand TOU: Static tariff with retailer templates
                self._aemo_only_mode = True
                self._amber_data = {}
                return await self.async_step_nz_retailer()
            elif provider == "other":
                # Other/Custom TOU: collect custom rates directly.
                self._aemo_only_mode = False
                self._amber_data = {}
                self._aemo_data = {CONF_AEMO_SPIKE_ENABLED: False}
                return await self.async_step_custom_tariff()
            else:
                # Default to Amber
                self._aemo_only_mode = False
                return await self.async_step_amber()

        return self.async_show_form(
            step_id="provider_selection",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ELECTRICITY_PROVIDER, default="amber"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in ELECTRICITY_PROVIDERS.items()
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    def _covau_energy_entity_valid(self, entity_id: str | None) -> bool:
        """Return whether an entity is a monotonic cumulative energy meter."""
        if not entity_id:
            return True
        state = self.hass.states.get(entity_id)
        if state is None:
            return False
        attributes = state.attributes or {}
        state_class = str(attributes.get("state_class") or "").lower()
        device_class = str(attributes.get("device_class") or "").lower()
        unit = str(attributes.get("unit_of_measurement") or "").lower()
        return (
            state_class == "total_increasing"
            and device_class == "energy"
            and unit in {"wh", "kwh", "mwh"}
        )

    def _auto_detect_covau_energy_entity(self, direction: str) -> str:
        """Best-effort PCC meter suggestion; the user still confirms it."""
        tokens = ("import", "consumption") if direction == "import" else ("export", "feed_in", "feedin")
        candidates = []
        states = getattr(self.hass.states, "async_all", lambda: [])()
        for state in states:
            entity_id = str(getattr(state, "entity_id", "") or "")
            if self._covau_energy_entity_valid(entity_id) and any(
                token in entity_id.lower() for token in tokens
            ):
                candidates.append(entity_id)
        return sorted(candidates)[0] if candidates else ""

    async def async_step_covau_postcode(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Filter the current SolarMax family by postcode/state."""
        errors: dict[str, str] = {}
        if user_input is not None:
            postcode = str(user_input.get(CONF_COVAU_POSTCODE) or "").strip()
            candidates = covau_plan_candidates(postcode)
            if not postcode.isdigit() or len(postcode) != 4:
                errors[CONF_COVAU_POSTCODE] = "invalid_postcode"
            elif not candidates:
                errors["base"] = "covau_no_supported_plans"
            else:
                self._covau_postcode = postcode
                self._covau_candidates = candidates
                return await self.async_step_covau_plan()
        return self.async_show_form(
            step_id="covau_postcode",
            data_schema=vol.Schema({
                vol.Required(CONF_COVAU_POSTCODE): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                )
            }),
            errors=errors,
        )

    async def async_step_covau_plan(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm distributor, exact immutable plan and settlement meters."""
        errors: dict[str, str] = {}
        candidates = getattr(self, "_covau_candidates", covau_plan_candidates(None))
        by_id = {item["plan_id"]: item for item in candidates}
        if user_input is not None:
            plan_id = str(user_input.get(CONF_COVAU_PLAN_ID) or "")
            metadata = by_id.get(plan_id)
            distributor = str(user_input.get(CONF_COVAU_DISTRIBUTOR) or "")
            import_entity = user_input.get(CONF_COVAU_IMPORT_ENERGY_ENTITY) or ""
            export_entity = user_input.get(CONF_COVAU_EXPORT_ENERGY_ENTITY) or ""
            if not self._covau_energy_entity_valid(import_entity):
                errors[CONF_COVAU_IMPORT_ENERGY_ENTITY] = "covau_energy_meter_invalid"
            if not self._covau_energy_entity_valid(export_entity):
                errors[CONF_COVAU_EXPORT_ENERGY_ENTITY] = "covau_energy_meter_invalid"
            if not errors and plan_id == "manual":
                self._covau_import_entity = import_entity
                self._covau_export_entity = export_entity
                return await self.async_step_covau_manual_tariff()
            if plan_id != "manual" and metadata is None:
                errors[CONF_COVAU_PLAN_ID] = "covau_unsupported_plan"
            elif metadata is not None and distributor != metadata["distributor"]:
                errors[CONF_COVAU_DISTRIBUTOR] = "covau_distributor_mismatch"
            if not errors:
                try:
                    raw = await async_fetch_covau_plan(self.hass, plan_id)
                    snapshot = normalize_covau_plan(
                        raw,
                        plan_id,
                        timezone_token=self.hass.config.time_zone,
                    )
                except Exception as err:
                    _LOGGER.warning("CovaU public plan fetch failed for %s: %s", plan_id, err)
                    errors["base"] = "cannot_connect"
                else:
                    self._covau_data = {
                        CONF_COVAU_POSTCODE: getattr(self, "_covau_postcode", ""),
                        CONF_COVAU_PLAN_ID: plan_id,
                        CONF_COVAU_DISTRIBUTOR: distributor,
                        CONF_COVAU_PLAN_RAW: raw,
                        CONF_COVAU_PLAN_SNAPSHOT: snapshot.to_dict(),
                        CONF_COVAU_IMPORT_ENERGY_ENTITY: import_entity,
                        CONF_COVAU_EXPORT_ENERGY_ENTITY: export_entity,
                    }
                    return await self.async_step_battery_system()

        import_default = self._auto_detect_covau_energy_entity("import")
        export_default = self._auto_detect_covau_energy_entity("export")
        plan_options = [
            SelectOptionDict(
                value=item["plan_id"],
                label=f"{item['display_name']} — {item['distributor']}",
            )
            for item in candidates
        ] + [SelectOptionDict(value="manual", label="Manual stepped SolarMax tariff")]
        distributor_options = sorted({item["distributor"] for item in candidates})
        return self.async_show_form(
            step_id="covau_plan",
            data_schema=vol.Schema({
                vol.Required(CONF_COVAU_PLAN_ID): SelectSelector(
                    SelectSelectorConfig(options=plan_options, mode=SelectSelectorMode.DROPDOWN)
                ),
                vol.Required(CONF_COVAU_DISTRIBUTOR): SelectSelector(
                    SelectSelectorConfig(
                        options=[SelectOptionDict(value=value, label=value) for value in distributor_options],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_COVAU_IMPORT_ENERGY_ENTITY,
                    description={"suggested_value": import_default} if import_default else None,
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                vol.Optional(
                    CONF_COVAU_EXPORT_ENERGY_ENTITY,
                    description={"suggested_value": export_default} if export_default else None,
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
            }),
            errors=errors,
        )

    async def async_step_covau_manual_tariff(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Validated manual fallback for withdrawn/account-specific SolarMax plans."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                day_rate = float(user_input["day_rate_c_per_kwh"])
                snapshot = validate_manual_covau_snapshot(
                    {
                        "plan_id": user_input.get("plan_id")
                        or "manual_covau_solarmax",
                        "display_name": user_input.get("display_name")
                        or "Manual CovaU SolarMax",
                        "distributor": user_input.get(CONF_COVAU_DISTRIBUTOR)
                        or "Manual",
                        "effective_date": user_input.get("effective_date") or "",
                        "supply_c_per_day": user_input["supply_c_per_day"],
                        "import_periods": [
                            {
                                "start": "00:00",
                                "end": "06:00",
                                "c_per_kwh": user_input[
                                    "overnight_rate_c_per_kwh"
                                ],
                            },
                            {
                                "start": "06:00",
                                "end": "11:00",
                                "c_per_kwh": day_rate,
                            },
                            {
                                "start": "11:00",
                                "end": "14:00",
                                "c_per_kwh": day_rate,
                            },
                            {
                                "start": "14:00",
                                "end": "15:00",
                                "c_per_kwh": day_rate,
                            },
                            {
                                "start": "15:00",
                                "end": "21:00",
                                "c_per_kwh": user_input[
                                    "peak_rate_c_per_kwh"
                                ],
                            },
                            {
                                "start": "21:00",
                                "end": "24:00",
                                "c_per_kwh": day_rate,
                            },
                        ],
                        "export_base_c_per_kwh": user_input[
                            "export_base_c_per_kwh"
                        ],
                        "free_import_start": "11:00",
                        "free_import_end": "14:00",
                        "free_import_cap_kwh": user_input[
                            "free_import_cap_kwh"
                        ],
                        "premium_export_start": "18:00",
                        "premium_export_end": "21:00",
                        "premium_export_cap_kwh": user_input[
                            "premium_export_cap_kwh"
                        ],
                        "premium_export_total_c_per_kwh": user_input[
                            "premium_export_total_c_per_kwh"
                        ],
                    },
                    timezone_token=self.hass.config.time_zone,
                )
            except (KeyError, TypeError, ValueError) as err:
                _LOGGER.debug("Manual CovaU tariff validation failed: %s", err)
                errors["base"] = "covau_manual_tariff_invalid"
            else:
                self._covau_data = {
                    CONF_COVAU_POSTCODE: getattr(self, "_covau_postcode", ""),
                    CONF_COVAU_PLAN_ID: snapshot.plan_id,
                    CONF_COVAU_DISTRIBUTOR: snapshot.distributor,
                    CONF_COVAU_PLAN_SNAPSHOT: snapshot.to_dict(),
                    CONF_COVAU_MANUAL_TARIFF: True,
                    CONF_COVAU_IMPORT_ENERGY_ENTITY: getattr(self, "_covau_import_entity", ""),
                    CONF_COVAU_EXPORT_ENERGY_ENTITY: getattr(self, "_covau_export_entity", ""),
                }
                return await self.async_step_battery_system()

        fields: dict[Any, Any] = {
            vol.Required("plan_id", default="manual_covau_solarmax"): TextSelector(),
            vol.Required("display_name", default="Manual CovaU SolarMax"): TextSelector(),
            vol.Required(CONF_COVAU_DISTRIBUTOR): TextSelector(),
            vol.Optional("effective_date", default=""): TextSelector(),
        }
        defaults = {
            "overnight_rate_c_per_kwh": 16.5,
            "day_rate_c_per_kwh": 35.17,
            "peak_rate_c_per_kwh": 58.78,
            "supply_c_per_day": 171.996,
            "export_base_c_per_kwh": 5.0,
            "free_import_cap_kwh": 50.0,
            "premium_export_total_c_per_kwh": 15.0,
            "premium_export_cap_kwh": 30.0,
        }
        for key, default in defaults.items():
            fields[vol.Required(key, default=default)] = NumberSelector(
                NumberSelectorConfig(min=0, max=1000, step=0.001, mode=NumberSelectorMode.BOX)
            )
        return self.async_show_form(
            step_id="covau_manual_tariff",
            data_schema=vol.Schema(fields),
            errors=errors,
        )

    async def async_step_flow_power_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle Flow Power setup - region and base rate only."""
        errors: dict[str, str] = {}

        if user_input is not None and CONF_FLOW_POWER_PLAN not in user_input:
            user_input = dict(user_input)
            try:
                selection, edit_tiers = _flow_power_form_selection(user_input)
                user_input[CONF_FLOW_POWER_PLAN] = selection
                if edit_tiers:
                    self._flow_power_pending_setup = user_input
                    return await self.async_step_flow_power_custom_export()
            except (KeyError, TypeError, ValueError):
                errors["base"] = "invalid_flow_power_plan"
            user_input[CONF_FLOW_POWER_HAPPY_HOUR_END] = (
                resolve_flow_power_happy_hour_end(
                    user_input.get(CONF_FLOW_POWER_HAPPY_HOUR_END)
                )
            )
            if errors:
                user_input = None

        if user_input is not None:
            # Apply sensible defaults for fields not shown during initial setup
            api_key = user_input.get(CONF_FLOWPOWER_API_KEY)
            user_input[CONF_FLOW_POWER_PRICE_SOURCE] = "kwatch" if api_key else "aemo"
            user_input[CONF_PEA_ENABLED] = True
            user_input[CONF_PEA_CUSTOM_VALUE] = None
            user_input[CONF_NETWORK_USE_MANUAL_RATES] = False
            user_input[CONF_AUTO_SYNC_ENABLED] = True
            user_input[CONF_BATTERY_CURTAILMENT_ENABLED] = False

            # Store Flow Power configuration — tariff collected in next step
            self._flow_power_data = user_input

            # AEMO Direct is the default - no Amber API needed
            self._amber_data = {}
            self._aemo_only_mode = False

            if api_key:
                validation_result = await validate_flow_power_api_key(
                    self.hass,
                    api_key,
                    user_input.get(CONF_FLOW_POWER_STATE, "NSW1"),
                )
                if not validation_result["success"]:
                    errors["base"] = validation_result.get("error", "cannot_connect")
                else:
                    self._flow_power_sites = validation_result.get("sites", [])
                    if len(self._flow_power_sites) == 1:
                        site = self._flow_power_sites[0]
                        self._flow_power_data[CONF_FLOWPOWER_NMI] = site["nmi"]
                        await _prefill_flow_power_network_tariff(
                            self.hass,
                            self._flow_power_data,
                            site,
                        )
                        return await self.async_step_flow_power_tariff()
                    if self._flow_power_sites:
                        return await self.async_step_flow_power_site()

            # Route to tariff selection (region-filtered)
            if not errors:
                return await self.async_step_flow_power_tariff()

        return self.async_show_form(
            step_id="flow_power_setup",
            data_schema=vol.Schema(
                {
                    vol.Required("flow_power_plan_id"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=value, label=label)
                                for value, label in FLOW_POWER_PLAN_IDS.items()
                                if value != "legacy_unclassified"
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required("flow_power_plan_region"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=value, label=label)
                                for value, label in FLOW_POWER_PLAN_REGIONS.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional("flow_power_tiered_export", default=False): BooleanSelector(),
                    vol.Required(CONF_FLOW_POWER_STATE, default="NSW1"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in FLOW_POWER_STATES.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_FLOW_POWER_BASE_RATE, default=FLOW_POWER_DEFAULT_BASE_RATE
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.0,
                            max=100.0,
                            step=0.01,
                            unit_of_measurement=self._selector_unit(),
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_FLOW_POWER_HAPPY_HOUR_END,
                        default=DEFAULT_FLOW_POWER_HAPPY_HOUR_END,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=value, label=label)
                                for value, label in FLOW_POWER_HAPPY_HOUR_END_OPTIONS.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(CONF_FLOWPOWER_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_flow_power_custom_export(self, user_input=None) -> FlowResult:
        pending = self._flow_power_pending_setup
        errors = {}
        if user_input is not None:
            try:
                selection = _flow_power_custom_export_selection(
                    pending[CONF_FLOW_POWER_PLAN], user_input,
                )
            except (KeyError, TypeError, ValueError):
                errors["base"] = "invalid_flow_power_plan"
            else:
                return await self.async_step_flow_power_setup({
                    **pending, CONF_FLOW_POWER_PLAN: selection,
                })
        return self.async_show_form(
            step_id="flow_power_custom_export", errors=errors,
            data_schema=_flow_power_custom_export_schema(pending[CONF_FLOW_POWER_PLAN], user_input),
        )

    async def async_step_flow_power_site(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Select the Flow Power residential site for a KWatch API key."""
        sites = getattr(self, "_flow_power_sites", [])
        errors: dict[str, str] = {}

        if user_input is not None:
            selected_nmi = user_input.get(CONF_FLOWPOWER_NMI)
            site = next((item for item in sites if item.get("nmi") == selected_nmi), None)
            if site:
                self._flow_power_data[CONF_FLOWPOWER_NMI] = selected_nmi
                await _prefill_flow_power_network_tariff(
                    self.hass,
                    self._flow_power_data,
                    site,
                )
                return await self.async_step_flow_power_tariff()
            errors["base"] = "invalid_site"

        return self.async_show_form(
            step_id="flow_power_site",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FLOWPOWER_NMI): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=site["nmi"],
                                    label=_flow_power_site_label(site),
                                )
                                for site in sites
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_flow_power_tariff(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select network tariff (region-filtered) for the v2 PEA formula."""
        errors: dict[str, str] = {}
        region = self._flow_power_data.get(CONF_FLOW_POWER_STATE, "NSW1")

        if user_input is not None:
            combined = user_input.get("fp_network_tariff_combined", "")
            if combined and ":" in combined:
                fp_network, fp_tariff_code = combined.split(":", 1)
                self._flow_power_data[CONF_FP_NETWORK] = fp_network
                self._flow_power_data[CONF_FP_TARIFF_CODE] = fp_tariff_code
                api_name = NETWORK_API_NAME.get(fp_network, fp_network.lower())
                self._flow_power_data[CONF_NETWORK_DISTRIBUTOR] = api_name
                self._flow_power_data[CONF_NETWORK_TARIFF_CODE] = fp_tariff_code
            else:
                self._flow_power_data[CONF_FP_NETWORK] = ""
                self._flow_power_data[CONF_FP_TARIFF_CODE] = ""
                self._flow_power_data.pop(CONF_NETWORK_DISTRIBUTOR, None)
                self._flow_power_data.pop(CONF_NETWORK_TARIFF_CODE, None)

            return await self.async_step_battery_system()

        # Build combined network+tariff dropdown for the region — all options loaded at render time
        from .tariff_utils import get_tariff_codes_for_network
        region_network_names = REGION_NETWORKS.get(region, [])
        fp_combined_options: dict[str, str] = {"": "None (use simple formula)"}
        for network_name in region_network_names:
            codes = await self.hass.async_add_executor_job(
                get_tariff_codes_for_network, network_name
            )
            for code, desc in codes.items():
                fp_combined_options[f"{network_name}:{code}"] = f"{network_name} — {desc}"

        stored_network = self._flow_power_data.get(CONF_FP_NETWORK, "")
        stored_tariff = self._flow_power_data.get(CONF_FP_TARIFF_CODE, "")
        current_combined = f"{stored_network}:{stored_tariff}" if (stored_network and stored_tariff) else ""
        if current_combined not in fp_combined_options:
            current_combined = ""

        return self.async_show_form(
            step_id="flow_power_tariff",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "fp_network_tariff_combined",
                        default=current_combined,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in fp_combined_options.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                }
            ),
            errors=errors,
        )

    async def _route_to_battery_setup(self) -> FlowResult:
        """Route to battery system setup based on selection."""
        if self._selected_battery_system == "amber_smartshift":
            return await self.async_step_amber_smartshift()
        if self._selected_battery_system == BATTERY_SYSTEM_SIGENERGY:
            return await self.async_step_sigenergy_credentials()
        elif self._selected_battery_system == BATTERY_SYSTEM_SUNGROW:
            return await self.async_step_sungrow()
        elif self._selected_battery_system == BATTERY_SYSTEM_FOXESS:
            return await self.async_step_foxess_connection()
        elif self._selected_battery_system == BATTERY_SYSTEM_GOODWE:
            return await self.async_step_goodwe_connection()
        elif self._selected_battery_system == BATTERY_SYSTEM_ALPHAESS:
            return await self.async_step_alphaess_modbus()
        elif self._selected_battery_system == BATTERY_SYSTEM_ESY_SUNHOME:
            return await self.async_step_esy_sunhome()
        elif self._selected_battery_system == BATTERY_SYSTEM_SOLAX:
            return await self.async_step_solax_battery()
        elif self._selected_battery_system == BATTERY_SYSTEM_SAJ_H2:
            return await self.async_step_saj_h2_battery()
        elif self._selected_battery_system == BATTERY_SYSTEM_FRONIUS_RESERVA:
            return await self.async_step_fronius_reserva_battery()
        elif self._selected_battery_system == BATTERY_SYSTEM_NEOVOLT:
            return await self.async_step_neovolt_battery()
        elif self._selected_battery_system == BATTERY_SYSTEM_SOLPLANET:
            return await self.async_step_solplanet_battery()
        elif self._selected_battery_system == BATTERY_SYSTEM_SOLAREDGE:
            return await self.async_step_solaredge()
        elif self._selected_battery_system == BATTERY_SYSTEM_ANKER_SOLIX:
            return await self.async_step_anker_solix()
        elif self._selected_battery_system == BATTERY_SYSTEM_CUSTOM:
            return await self.async_step_custom_battery()
        else:
            return await self.async_step_tesla_provider()

    async def async_step_battery_connection_profile_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose the battery connection bundle during initial setup."""
        battery_system = self._selected_battery_system or BATTERY_SYSTEM_TESLA
        profiles = profiles_for_system(battery_system)
        errors: dict[str, str] = {}
        accepted_domains = {
            domain for profile in profiles for domain in profile.upstream_domains
        }
        upstream_entries = [
            entry
            for domain in sorted(accepted_domains)
            for entry in self.hass.config_entries.async_entries(domain)
        ]

        if user_input is not None:
            profile_id = str(user_input.get(CONF_BATTERY_CONNECTION_PROFILE) or "")
            profile = PROFILE_REGISTRY.get(profile_id)
            selected_entry_id = str(
                user_input.get(CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID) or ""
            ).strip()
            anchor_entity = str(
                user_input.get(CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY) or ""
            ).strip()
            if profile is None or profile.battery_system != battery_system:
                errors[CONF_BATTERY_CONNECTION_PROFILE] = "invalid_connection_profile"
            elif profile.requires_upstream:
                if not selected_entry_id and len(upstream_entries) == 1:
                    selected_entry_id = upstream_entries[0].entry_id
                selected_entry = (
                    self.hass.config_entries.async_get_entry(selected_entry_id)
                    if selected_entry_id
                    else None
                )
                yaml_anchor_allowed = (
                    battery_system == BATTERY_SYSTEM_SUNGROW
                    and "modbus" in profile.upstream_domains
                )
                if selected_entry is None and not (yaml_anchor_allowed and anchor_entity):
                    errors[CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID] = (
                        "battery_integration_source_required"
                    )
                elif selected_entry is not None and selected_entry.domain not in profile.upstream_domains:
                    errors[CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID] = (
                        "battery_integration_source_mismatch"
                    )

                if not errors and (
                    profile.route_kind == "ha_monitoring"
                    or profile.profile_id in {"goodwe_ha", "solaredge_ha_only", "solplanet_control"}
                ):
                    catalog = discover_battery_sensor_catalog(
                        self.hass,
                        battery_system=battery_system,
                        profile_id=profile.profile_id,
                        allowed_domains=profile.upstream_domains,
                        config_entry_id=selected_entry_id or None,
                        anchor_entity_id=anchor_entity or None,
                        display_mode="all",
                    )
                    _canonical, missing = discover_canonical_entities(
                        catalog,
                        battery_system=battery_system,
                    )
                    if missing:
                        errors["base"] = "battery_integration_missing_telemetry"

                    if not errors and profile.profile_id == "goodwe_ha":
                        inferred_prefix = infer_entity_prefix(_canonical)
                        ems_prefix, goodwe_error = await validate_goodwe_ha_profile(
                            self.hass, inferred_prefix
                        )
                        if goodwe_error:
                            errors["base"] = goodwe_error
                        else:
                            self._battery_profile_data = {
                                CONF_GOODWE_EMS_ENTITY_PREFIX: ems_prefix,
                            }

            if not errors and profile is not None:
                if not profile.requires_upstream:
                    selected_entry_id = ""
                    anchor_entity = ""
                self._battery_profile_data = {
                    **getattr(self, "_battery_profile_data", {}),
                    CONF_BATTERY_CONNECTION_PROFILE: profile.profile_id,
                    CONF_BATTERY_SENSOR_DISPLAY_MODE: user_input.get(
                        CONF_BATTERY_SENSOR_DISPLAY_MODE,
                        BATTERY_SENSOR_DISPLAY_RECOMMENDED,
                    ),
                }
                if battery_system == BATTERY_SYSTEM_SOLPLANET:
                    self._battery_profile_data[CONF_SOLPLANET_PROFILE_EXPLICIT] = True
                if selected_entry_id:
                    self._battery_profile_data[
                        CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID
                    ] = selected_entry_id
                if anchor_entity:
                    self._battery_profile_data[
                        CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY
                    ] = anchor_entity
                if profile.monitoring_only:
                    self._ml_options[CONF_MONITORING_MODE] = True
                if profile.route_value is not None:
                    route_key = {
                        BATTERY_SYSTEM_SUNGROW: CONF_SUNGROW_CONNECTION_TYPE,
                        BATTERY_SYSTEM_FOXESS: CONF_FOXESS_CONNECTION_TYPE,
                        BATTERY_SYSTEM_ALPHAESS: CONF_ALPHAESS_CONNECTION_TYPE,
                        BATTERY_SYSTEM_ANKER_SOLIX: CONF_ANKER_SOLIX_CONNECTION_TYPE,
                    }.get(battery_system)
                    if route_key:
                        self._battery_profile_data[route_key] = profile.route_value
                if battery_system == BATTERY_SYSTEM_GOODWE:
                    # This form is the only place the whole-site sensor is set
                    # during setup (the direct connection form that may follow
                    # does not repeat it), so a later submission here, including
                    # one that clears the field, replaces any earlier value.
                    site_solar = str(
                        user_input.get(CONF_CUSTOM_SOLAR_POWER_ENTITY) or ""
                    ).strip()
                    if site_solar:
                        self._battery_profile_data[
                            CONF_CUSTOM_SOLAR_POWER_ENTITY
                        ] = site_solar
                    else:
                        self._battery_profile_data.pop(
                            CONF_CUSTOM_SOLAR_POWER_ENTITY, None
                        )
                if profile.profile_id == "goodwe_ha":
                    self._battery_profile_data[CONF_GOODWE_EMS_CONTROL_MODE] = (
                        GOODWE_EMS_CONTROL_ENTITY
                    )
                elif profile.profile_id == "goodwe_direct":
                    self._battery_profile_data[CONF_GOODWE_EMS_CONTROL_MODE] = (
                        GOODWE_EMS_CONTROL_DIRECT
                    )

                if profile.route_kind == "ha_monitoring" or profile.profile_id in {
                    "goodwe_ha",
                    "solaredge_ha_only",
                }:
                    return self._create_final_entry()
                return await self._route_to_battery_setup()

        schema_fields: dict[Any, Any] = {
            vol.Required(
                CONF_BATTERY_CONNECTION_PROFILE,
                default=profiles[0].profile_id,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=profile.profile_id, label=profile.label)
                        for profile in profiles
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_BATTERY_SENSOR_DISPLAY_MODE,
                default=BATTERY_SENSOR_DISPLAY_RECOMMENDED,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=value, label=label)
                        for value, label in BATTERY_SENSOR_DISPLAY_MODES.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        }
        if upstream_entries:
            schema_fields[
                vol.Optional(CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID)
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(
                            value=source.entry_id,
                            label=f"{source.title or source.entry_id} ({source.domain})",
                        )
                        for source in upstream_entries
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        if battery_system == BATTERY_SYSTEM_SUNGROW:
            schema_fields[
                vol.Optional(CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY)
            ] = EntitySelector(EntitySelectorConfig(domain="sensor"))
        if battery_system == BATTERY_SYSTEM_GOODWE:
            schema_fields.update(goodwe_site_solar_schema())
        return self.async_show_form(
            step_id="battery_connection_profile_setup",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
        )

    def _create_final_entry(self) -> FlowResult:
        """Create final config entry after battery connection is established.

        Merges all collected data and creates the entry. Fine-tuning
        (curtailment, weather, demand charges, EV, inverter config, etc.)
        is done via the options flow or mobile app.
        """
        data = {
            **self._amber_data,
            **self._teslemetry_data,
            **self._site_data,
            **self._aemo_data,
            **self._agl_data,
            **self._globird_data,
            **self._covau_data,
            **self._flow_power_data,
            **self._octopus_data,
            **self._localvolts_data,
            **self._tesla_electric_data,
            **self._epex_data,
            **getattr(self, "_sigenergy_data", {}),
            **getattr(self, "_sungrow_data", {}),
            **getattr(self, "_foxess_data", {}),
            **getattr(self, "_goodwe_data", {}),
            **getattr(self, "_alphaess_data", {}),
            **getattr(self, "_esy_sunhome_data", {}),
            **getattr(self, "_solax_data", {}),
            **getattr(self, "_saj_h2_data", {}),
            **getattr(self, "_fronius_reserva_data", {}),
            **getattr(self, "_neovolt_data", {}),
            **getattr(self, "_solplanet_data", {}),
            **getattr(self, "_solaredge_data", {}),
            **getattr(self, "_anker_solix_data", {}),
            **getattr(self, "_custom_battery_data", {}),
            **getattr(self, "_amber_smartshift_data", {}),
            **getattr(self, "_battery_profile_data", {}),
            CONF_ELECTRICITY_PROVIDER: self._selected_electricity_provider,
        }

        # Set battery system type
        if self._selected_battery_system:
            data[CONF_BATTERY_SYSTEM] = self._selected_battery_system

        # Include custom tariff data if configured
        if self._custom_tariff_data:
            data["initial_custom_tariff"] = self._custom_tariff_data

        # Include NZ config if set
        if hasattr(self, "_nz_config"):
            data.update(self._nz_config)

        # Include optimization provider selection
        data[CONF_OPTIMIZATION_PROVIDER] = self._optimization_provider
        if self._ml_options:
            data.update(self._ml_options)
        if data.get(
            CONF_SUNGROW_CONNECTION_TYPE,
            SUNGROW_CONNECTION_DIRECT,
        ) == SUNGROW_CONNECTION_IHOMEMANAGER:
            # iHomeManager is an explicitly telemetry-only forwarding path.
            # Never allow later optimizer defaults to turn control back on.
            data[CONF_MONITORING_MODE] = True

        # Tesla EV API provider (chosen during async_step_tesla_provider).
        # Defaults to "none" so non-Tesla setups stay clean.
        ev_provider_choice = getattr(
            self, "_tesla_ev_provider", TESLA_EV_API_PROVIDER_NONE
        )
        data[CONF_TESLA_EV_API_PROVIDER] = ev_provider_choice
        ev_token = getattr(self, "_tesla_ev_teslemetry_token", None)
        if ev_token:
            data[CONF_TESLA_EV_TELEMETRY_TOKEN] = ev_token

        # Set appropriate title based on battery system and provider
        battery_label = {
            "amber_smartshift": "Amber Smart Shift",
            BATTERY_SYSTEM_SIGENERGY: "Sigenergy",
            BATTERY_SYSTEM_SUNGROW: "Sungrow",
            BATTERY_SYSTEM_FOXESS: "FoxESS",
            BATTERY_SYSTEM_GOODWE: "GoodWe",
            BATTERY_SYSTEM_ALPHAESS: "AlphaESS",
            BATTERY_SYSTEM_ESY_SUNHOME: "ESY Sunhome",
            BATTERY_SYSTEM_SOLAX: "Solax",
            BATTERY_SYSTEM_SAJ_H2: "SAJ H2",
            BATTERY_SYSTEM_FRONIUS_RESERVA: "Fronius GEN24 storage",
            BATTERY_SYSTEM_NEOVOLT: "Neovolt",
            BATTERY_SYSTEM_SOLPLANET: "Solplanet",
            BATTERY_SYSTEM_SOLAREDGE: "SolarEdge",
            BATTERY_SYSTEM_ANKER_SOLIX: "Anker Solix",
            BATTERY_SYSTEM_CUSTOM: "Custom",
        }.get(self._selected_battery_system, "")

        if battery_label:
            title = f"PowerSync - {battery_label}"
        elif self._aemo_only_mode:
            title = "PowerSync Globird"
        elif self._selected_electricity_provider == "flow_power":
            title = "PowerSync Flow Power"
        elif self._selected_electricity_provider == "agl":
            title = "PowerSync AGL Battery Rewards"
        elif self._selected_electricity_provider == "covau":
            title = "PowerSync CovaU SolarMax"
        elif self._selected_electricity_provider == "localvolts":
            title = "PowerSync Localvolts"
        elif self._selected_electricity_provider == tesla_electric.PROVIDER:
            title = "PowerSync Tesla Electric"
        elif self._selected_electricity_provider == "octopus":
            title = "PowerSync Octopus"
        elif self._selected_electricity_provider == "other":
            title = "PowerSync Custom TOU"
        else:
            title = "PowerSync Amber"

        return self.async_create_entry(title=title, data=data)

    async def async_step_octopus(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle Octopus Energy UK configuration."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Build tariff code from product + region
            product_key = user_input.get(CONF_OCTOPUS_PRODUCT, "agile")
            region = user_input.get(CONF_OCTOPUS_REGION, "C")

            # Map product selection to actual product codes
            product_code = OCTOPUS_PRODUCT_CODES.get(
                product_key, OCTOPUS_PRODUCT_CODES["agile"]
            )

            # Validate by fetching current prices
            try:
                from .octopus_api import OctopusAPIClient

                client = OctopusAPIClient(async_get_clientsession(self.hass))

                # Dynamically discover current Tracker product code
                if product_key == "tracker":
                    try:
                        discovered = await client.discover_tracker_product()
                        if discovered:
                            product_code = discovered
                    except Exception:
                        pass  # Fall back to hardcoded

                tariff_code = f"E-1R-{product_code}-{region}"

                # Get export product/tariff codes if available
                export_product_code = OCTOPUS_EXPORT_PRODUCT_CODES.get(product_key)
                export_tariff_code = (
                    f"E-1R-{export_product_code}-{region}"
                    if export_product_code
                    else None
                )

                from .octopus_bridge import read_snapshot
                selected_source = read_snapshot(self.hass, user_input) if user_input.get("octopus_import_meter") else None
                if selected_source:
                    tariff_code = selected_source.get("tariff_code") or tariff_code
                    product_code = selected_source.get("product_code") or product_code
                    rates = selected_source["forecast"]
                else:
                    rates = await client.get_current_rates(product_code, tariff_code, page_size=5)

                if not rates:
                    errors["base"] = "no_prices"
                    _LOGGER.error(
                        "No Octopus prices found for tariff %s in region %s",
                        tariff_code,
                        region,
                    )
            except Exception as err:
                errors["base"] = "cannot_connect"
                _LOGGER.exception("Error validating Octopus tariff: %s", err)

            if not errors:
                # Store Octopus data
                self._octopus_data = {
                    CONF_OCTOPUS_PRODUCT: product_key,
                    CONF_OCTOPUS_REGION: region,
                    **{key: user_input[key] for key in ("octopus_import_meter", "octopus_export_meter") if key in user_input},
                    CONF_OCTOPUS_PRODUCT_CODE: product_code,
                    CONF_OCTOPUS_TARIFF_CODE: tariff_code,
                    CONF_OCTOPUS_EXPORT_PRODUCT_CODE: export_product_code,
                    CONF_OCTOPUS_EXPORT_TARIFF_CODE: export_tariff_code,
                }

                _LOGGER.info(
                    "Octopus tariff validated: product=%s, tariff=%s, region=%s",
                    product_code,
                    tariff_code,
                    region,
                )

                # Route to battery system selection
                return await self.async_step_battery_system()

        # Build form schema
        data_schema = vol.Schema(
            {
                **_octopus_source_fields(self.hass, {**self.config_entry.data, **self.config_entry.options} if hasattr(self, "config_entry") else {}),
                    vol.Required(CONF_OCTOPUS_PRODUCT, default="agile"): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in OCTOPUS_PRODUCTS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_OCTOPUS_REGION, default="C"): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in OCTOPUS_GSP_REGIONS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="octopus",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "octopus_url": "https://octopus.energy/smart/agile/",
            },
        )


    async def async_step_amber(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle Amber API token entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Validate Amber API token
            validation_result = await validate_amber_token(
                self.hass, user_input[CONF_AMBER_API_TOKEN]
            )

            if validation_result["success"]:
                self._amber_data = user_input
                self._amber_sites = validation_result.get("sites", [])
                # For non-Tesla batteries, select the Amber site
                if (
                    self._selected_battery_system != BATTERY_SYSTEM_TESLA
                    and self._amber_sites
                ):
                    active_sites = [
                        s for s in self._amber_sites if s.get("status") == "active"
                    ]
                    # Always show site picker so user can confirm/change the NMI
                    return await self.async_step_amber_site_selection()
                # Route to battery system selection
                return await self.async_step_battery_system()
            else:
                errors["base"] = validation_result.get("error", "unknown")

        data_schema = vol.Schema(
            {
                vol.Required(CONF_AMBER_API_TOKEN): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )

        return self.async_show_form(
            step_id="amber",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "amber_url": "https://app.amber.com.au/developers",
            },
        )

    async def async_step_amber_site_selection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle Amber site selection for non-Tesla users with multiple sites."""
        errors: dict[str, str] = {}

        if user_input is not None:
            amber_site_id = user_input.get(CONF_AMBER_SITE_ID)
            if not amber_site_id:
                errors["base"] = "no_site_selected"
            else:
                self._site_data[CONF_AMBER_SITE_ID] = amber_site_id
                self._site_data.setdefault(CONF_AUTO_SYNC_ENABLED, True)
                self._site_data.setdefault(CONF_AMBER_FORECAST_TYPE, "predicted")
                return await self.async_step_battery_system()

        amber_site_list: list[SelectOptionDict] = []
        default_amber_site = None
        for site in self._amber_sites:
            site_id = site["id"]
            site_nmi = site.get("nmi", site_id)
            site_status = site.get("status", "unknown")
            if site_status == "active":
                label = f"{site_nmi} (Active)"
                if default_amber_site is None:
                    default_amber_site = site_id
            elif site_status == "closed":
                label = f"{site_nmi} (Closed)"
            else:
                label = f"{site_nmi} ({site_status})"
            amber_site_list.append(SelectOptionDict(value=site_id, label=label))

        data_schema = vol.Schema({
            vol.Required(CONF_AMBER_SITE_ID, default=default_amber_site): SelectSelector(
                SelectSelectorConfig(
                    options=amber_site_list,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        })

        return self.async_show_form(
            step_id="amber_site_selection",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_epex(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle EPEX Day-Ahead (EU) configuration."""
        errors: dict[str, str] = {}

        if user_input is not None:
            region = user_input.get(CONF_EPEX_REGION, "DE")
            surcharge = user_input.get(CONF_EPEX_SURCHARGE, 0.0)
            tax_percent = user_input.get(CONF_EPEX_TAX_PERCENT, 0.0)
            export_rate = user_input.get(CONF_EPEX_EXPORT_RATE, 0.0)
            export_source = user_input.get(
                CONF_EPEX_EXPORT_SOURCE, EPEX_EXPORT_SOURCE_FIXED_RATE
            )
            import_price_entity = _normalize_optional_entity(
                user_input.get(CONF_EPEX_IMPORT_PRICE_ENTITY)
            )
            export_price_entity = _normalize_optional_entity(
                user_input.get(CONF_EPEX_EXPORT_PRICE_ENTITY)
            )

            # Validate by fetching prices from EPEX API
            try:
                from .epex_api import EPEXAPIClient

                client = EPEXAPIClient(async_get_clientsession(self.hass))
                valid = await client.validate_region(region)

                if not valid:
                    errors["base"] = "no_prices"
                    _LOGGER.error("No EPEX prices found for region %s", region)
            except Exception as err:
                errors["base"] = "cannot_connect"
                _LOGGER.exception("Error validating EPEX region: %s", err)

            if not errors:
                self._epex_data = {
                    CONF_EPEX_REGION: region,
                    CONF_EPEX_SURCHARGE: surcharge,
                    CONF_EPEX_TAX_PERCENT: tax_percent,
                    CONF_EPEX_EXPORT_RATE: export_rate,
                    CONF_EPEX_EXPORT_SOURCE: export_source,
                }
                if import_price_entity:
                    self._epex_data[CONF_EPEX_IMPORT_PRICE_ENTITY] = (
                        import_price_entity
                    )
                if export_price_entity:
                    self._epex_data[CONF_EPEX_EXPORT_PRICE_ENTITY] = export_price_entity

                _LOGGER.info(
                    "EPEX config validated: region=%s, surcharge=%.1f ct, tax=%.1f%%, export=%.1f ct, import_entity=%s, export_entity=%s",
                    region,
                    surcharge,
                    tax_percent,
                    export_rate,
                    import_price_entity or "none",
                    export_price_entity or "none",
                )

                # Route to battery system selection
                return await self.async_step_battery_system()

        data_schema = vol.Schema(
            {
                vol.Required(CONF_EPEX_REGION, default="DE"): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in EPEX_REGIONS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_EPEX_SURCHARGE, default=0.0): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=50, step=0.1, unit_of_measurement="ct/kWh",
                    )
                ),
                vol.Optional(CONF_EPEX_TAX_PERCENT, default=0.0): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=50, step=0.5, unit_of_measurement="%",
                    )
                ),
                vol.Optional(CONF_EPEX_EXPORT_RATE, default=0.0): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=50, step=0.1, unit_of_measurement="ct/kWh",
                    )
                ),
                vol.Required(
                    CONF_EPEX_EXPORT_SOURCE,
                    default=EPEX_EXPORT_SOURCE_FIXED_RATE,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=key, label=label)
                            for key, label in EPEX_EXPORT_SOURCES.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_EPEX_IMPORT_PRICE_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="sensor")
                ),
                vol.Optional(CONF_EPEX_EXPORT_PRICE_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="sensor")
                ),
            }
        )

        return self.async_show_form(
            step_id="epex",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_tesla_electric(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose the electricity network for the Tesla Electric plan."""
        if user_input is not None:
            self._tesla_electric_network = user_input[tesla_electric.CONF_NETWORK]
            return await self.async_step_tesla_electric_plan()
        return self.async_show_form(
            step_id="tesla_electric", data_schema=_tesla_electric_network_schema()
        )

    async def async_step_tesla_electric_plan(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm the plan's rates."""
        errors: dict[str, str] = {}
        network = self._tesla_electric_network
        values = _tesla_electric_plan_defaults(network)
        if user_input is not None:
            settings = _tesla_electric_settings(network, user_input)
            errors = tesla_electric.validate_plan(settings)
            if not errors:
                self._tesla_electric_data = settings
                return await self.async_step_battery_system()
            values = user_input
        return self.async_show_form(
            step_id="tesla_electric_plan",
            data_schema=_tesla_electric_plan_schema(
                values, self._selector_unit(), self._selector_unit("daily")
            ),
            errors=errors,
        )

    async def async_step_localvolts(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle Localvolts API configuration."""
        errors: dict[str, str] = {}

        if user_input is not None:
            validation = await validate_localvolts_credentials(
                self.hass,
                user_input[CONF_LOCALVOLTS_API_KEY],
                user_input[CONF_LOCALVOLTS_PARTNER_ID],
                user_input[CONF_LOCALVOLTS_NMI],
            )
            if validation["success"]:
                self._localvolts_data = user_input
                # Route to battery system selection
                return await self.async_step_battery_system()
            else:
                errors["base"] = validation.get("error", "cannot_connect")

        data_schema = vol.Schema(
            {
                vol.Required(CONF_LOCALVOLTS_API_KEY): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Required(CONF_LOCALVOLTS_PARTNER_ID): TextSelector(),
                vol.Required(CONF_LOCALVOLTS_NMI): TextSelector(),
                vol.Required(CONF_AEMO_REGION): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=key, label=label)
                            for key, label in AEMO_REGIONS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="localvolts",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_battery_system(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Let user choose battery system - Tesla or Sigenergy (first step)."""
        if user_input is not None:
            self._selected_battery_system = user_input.get(
                CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA
            )

            if self._selected_battery_system == BATTERY_SYSTEM_CUSTOM:
                self._optimization_provider = OPT_PROVIDER_POWERSYNC
                return await self.async_step_custom_battery()

            # Keep setup and post-setup optimization pages aligned.
            return await self.async_step_ml_options()

        return self.async_show_form(
            step_id="battery_system",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BATTERY_SYSTEM, default=BATTERY_SYSTEM_TESLA
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in BATTERY_SYSTEMS.items()
                            ],
                            # Keep this as a dropdown so newer battery systems
                            # do not get pushed below the fold in the setup UI.
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    async def async_step_custom_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure a planner-only custom battery system using HA entities."""
        default_capacity_wh, default_charge_w, default_discharge_w = (
            _default_optimizer_specs_for(BATTERY_SYSTEM_CUSTOM)
        )
        default_capacity_kwh = default_capacity_wh / 1000
        default_charge_kw = default_charge_w / 1000
        default_discharge_kw = default_discharge_w / 1000

        if user_input is not None:
            self._custom_battery_data = {
                CONF_CUSTOM_BATTERY_LEVEL_ENTITY: user_input[
                    CONF_CUSTOM_BATTERY_LEVEL_ENTITY
                ],
                CONF_CUSTOM_BATTERY_POWER_ENTITY: user_input[
                    CONF_CUSTOM_BATTERY_POWER_ENTITY
                ],
                CONF_CUSTOM_GRID_POWER_ENTITY: user_input[
                    CONF_CUSTOM_GRID_POWER_ENTITY
                ],
                CONF_CUSTOM_SOLAR_POWER_ENTITY: user_input[
                    CONF_CUSTOM_SOLAR_POWER_ENTITY
                ],
                CONF_CUSTOM_LOAD_POWER_ENTITY: user_input[
                    CONF_CUSTOM_LOAD_POWER_ENTITY
                ],
            }
            backup_reserve = (
                user_input.get(
                    CONF_OPTIMIZATION_BACKUP_RESERVE,
                    int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
                )
                / 100.0
            )
            capacity_wh = _form_kwh_to_wh(
                user_input.get(CONF_OPTIMIZATION_BATTERY_CAPACITY_WH),
                default_capacity_kwh,
            )
            charge_w = _form_kw_to_w(
                user_input.get(CONF_OPTIMIZATION_MAX_CHARGE_W),
                default_charge_kw,
            )
            discharge_w = _form_kw_to_w(
                user_input.get(CONF_OPTIMIZATION_MAX_DISCHARGE_W),
                default_discharge_kw,
            )
            max_grid_export_w = _form_optional_kw_to_w(
                user_input.get(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W)
            )
            max_grid_import_w = _form_optional_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W)
                )
            self._optimization_provider = OPT_PROVIDER_POWERSYNC
            self._ml_options.update(
                {
                    CONF_OPTIMIZATION_PROVIDER: OPT_PROVIDER_POWERSYNC,
                    CONF_OPTIMIZATION_ENABLED: True,
                    CONF_MONITORING_MODE: True,
                    CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA: False,
                    CONF_OPTIMIZATION_EV_INTEGRATION: False,
                    CONF_OPTIMIZATION_COST_FUNCTION: COST_FUNCTION_COST,
                    CONF_OPTIMIZATION_BACKUP_RESERVE: backup_reserve,
                    CONF_OPTIMIZATION_BATTERY_CAPACITY_WH: capacity_wh,
                    CONF_OPTIMIZATION_MAX_CHARGE_W: charge_w,
                    CONF_OPTIMIZATION_MAX_DISCHARGE_W: discharge_w,
                    CONF_OPTIMIZATION_MAX_GRID_IMPORT_W: max_grid_import_w,
                    CONF_OPTIMIZATION_ALLOW_GRID_CHARGE: bool(
                        user_input.get(CONF_OPTIMIZATION_ALLOW_GRID_CHARGE, True)
                    ),
                    CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED: False,
                    CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED: False,
                }
            )
            if max_grid_export_w is not None:
                self._ml_options[CONF_OPTIMIZATION_MAX_GRID_EXPORT_W] = (
                    max_grid_export_w
                )
            return self._create_final_entry()

        return self.async_show_form(
            step_id="custom_battery",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_CUSTOM_BATTERY_LEVEL_ENTITY
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_CUSTOM_BATTERY_POWER_ENTITY
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_CUSTOM_GRID_POWER_ENTITY
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_CUSTOM_SOLAR_POWER_ENTITY
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_CUSTOM_LOAD_POWER_ENTITY
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_OPTIMIZATION_BACKUP_RESERVE,
                        default=int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=100,
                            step=1,
                            unit_of_measurement="%",
                            mode=NumberSelectorMode.SLIDER,
                        )
                    ),
                    vol.Required(
                        CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                        default=default_capacity_kwh,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=200,
                            step=0.1,
                            unit_of_measurement="kWh",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_OPTIMIZATION_MAX_CHARGE_W,
                        default=default_charge_kw,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.1,
                            max=50,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_OPTIMIZATION_MAX_DISCHARGE_W,
                        default=default_discharge_kw,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.1,
                            max=50,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=100,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=100,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
                        default=True,
                    ): BooleanSelector(),
                }
            ),
        )

    async def async_step_optimization_provider(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Let user choose optimization provider - native battery or Smart Optimization."""
        errors: dict[str, str] = {}

        if user_input is not None:
            provider = user_input.get(CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_NATIVE)
            self._optimization_provider = provider

            if provider == OPT_PROVIDER_POWERSYNC:
                return await self.async_step_ml_options()
            else:
                # User wants native battery optimization - proceed to battery connection
                return await self.async_step_battery_connection_profile_setup()

        # Get the native optimization name based on battery system
        native_name = OPTIMIZATION_PROVIDER_NATIVE_NAMES.get(
            self._selected_battery_system, "Battery"
        )

        providers = _optimization_provider_options_for_battery(
            self._selected_battery_system
        )

        return self.async_show_form(
            step_id="optimization_provider",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_OPTIMIZATION_PROVIDER, default=OPT_PROVIDER_POWERSYNC
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in providers.items()
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "battery_name": native_name,
            },
        )

    async def async_step_ml_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure Smart Optimization options."""
        battery_system = self._selected_battery_system or BATTERY_SYSTEM_TESLA
        is_tesla = battery_system == BATTERY_SYSTEM_TESLA
        # Tesla Electric's plan permits monitoring only.
        monitoring_locked = bool(self._tesla_electric_data)
        default_capacity_wh, default_charge_w, default_discharge_w = (
            _default_optimizer_specs_for(battery_system)
        )
        default_capacity_kwh = default_capacity_wh / 1000
        default_charge_kw = default_charge_w / 1000
        default_discharge_kw = default_discharge_w / 1000
        is_solplanet = battery_system == BATTERY_SYSTEM_SOLPLANET
        errors: dict[str, str] = {}
        solplanet_specs: dict[str, int] = {}

        if user_input is not None:
            user_input = _flatten_optimization_sections(user_input)
            if is_solplanet:
                try:
                    solplanet_specs = _solplanet_setup_battery_specs(user_input)
                except ValueError:
                    errors["base"] = "solplanet_battery_specs_required"

        if user_input is not None and not errors:
            optimization_provider = user_input.get(
                CONF_OPTIMIZATION_PROVIDER,
                OPT_PROVIDER_POWERSYNC,
            )
            try:
                initial_grid_charge_blackout_windows = (
                    normalize_grid_charge_blackout_windows(
                        user_input.get(
                            CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS,
                            [],
                        )
                    )
                )
            except ValueError:
                # Do not persist malformed legacy/text-client input during
                # setup. The options form also shows the field-specific error.
                return await self.async_step_ml_options()
            self._optimization_provider = optimization_provider
            self._ml_options = {
                CONF_MONITORING_MODE: monitoring_locked or bool(
                    user_input.get(CONF_MONITORING_MODE, False)
                )
            }
            if optimization_provider == OPT_PROVIDER_POWERSYNC:
                spread_export_enabled = (
                    False
                    if is_tesla
                    else bool(
                        user_input.get(CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED, False)
                    )
                )
                spread_import_enabled = (
                    False
                    if is_tesla
                    else bool(
                        user_input.get(CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED, False)
                    )
                )
                auto_apply_reserve_enabled = bool(
                    user_input.get(CONF_OPTIMIZATION_AUTO_APPLY_RESERVE, False)
                )
                disable_idle = bool(
                    user_input.get(CONF_OPTIMIZATION_DISABLE_IDLE, False)
                )
                battery_efficiency_learning_enabled = bool(
                    user_input.get(
                        CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING,
                        True,
                    )
                )
                backup_reserve = (
                    user_input.get(
                        CONF_OPTIMIZATION_BACKUP_RESERVE,
                        int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
                    )
                    / 100.0
                )
                self._ml_options.update({
                    CONF_OPTIMIZATION_ENABLED: bool(
                        user_input.get(CONF_OPTIMIZATION_ENABLED, True)
                    ),
                    CONF_OPTIMIZATION_AUTO_APPLY_RESERVE: auto_apply_reserve_enabled,
                    CONF_OPTIMIZATION_MANUAL_RESERVE: backup_reserve,
                    CONF_OPTIMIZATION_EV_INTEGRATION: bool(
                        user_input.get(CONF_OPTIMIZATION_EV_INTEGRATION, False)
                    ),
                    CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA: bool(user_input.get(CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA, False)),
                    CONF_OPTIMIZATION_LOAD_ENTITY: (
                        _normalize_optional_entity(
                            user_input.get(CONF_OPTIMIZATION_LOAD_ENTITY)
                        )
                    ),
                    CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY: (
                        _normalize_optional_entity(
                            user_input.get(CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY)
                        )
                    ),
                    CONF_OPTIMIZATION_COST_FUNCTION: COST_FUNCTION_COST,
                    CONF_OPTIMIZATION_BACKUP_RESERVE: backup_reserve,
                    CONF_HARDWARE_BACKUP_RESERVE: user_input.get(
                        CONF_HARDWARE_BACKUP_RESERVE,
                        int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
                    )
                    / 100.0,
                    CONF_OPTIMIZATION_BATTERY_CAPACITY_WH: _form_kwh_to_wh(
                        user_input.get(CONF_OPTIMIZATION_BATTERY_CAPACITY_WH),
                        default_capacity_kwh,
                    ),
                    CONF_OPTIMIZATION_MAX_CHARGE_W: _form_kw_to_w(
                        user_input.get(CONF_OPTIMIZATION_MAX_CHARGE_W),
                        default_charge_kw,
                    ),
                    CONF_OPTIMIZATION_MAX_DISCHARGE_W: _form_kw_to_w(
                        user_input.get(CONF_OPTIMIZATION_MAX_DISCHARGE_W),
                        default_discharge_kw,
                    ),
                    CONF_OPTIMIZATION_MAX_GRID_IMPORT_W: _form_optional_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W)
                ),
                    CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE: (
                        _form_optional_cents_to_price(
                            user_input.get(CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE)
                        )
                    ),
                    CONF_OPTIMIZATION_MIN_EXPORT_PRICE: (
                        _form_nonnegative_cents_to_price(
                            user_input.get(CONF_OPTIMIZATION_MIN_EXPORT_PRICE)
                        )
                    ),
                    CONF_OPTIMIZATION_BACKUP_ENERGY_WH: _form_kwh_to_wh(
                        user_input.get(CONF_OPTIMIZATION_BACKUP_ENERGY_WH),
                        DEFAULT_OPTIMIZATION_BACKUP_ENERGY_WH / 1000,
                    ),
                    CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W: _form_kw_to_w(
                        user_input.get(
                            CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W
                        ),
                        DEFAULT_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W / 1000,
                    ),
                    CONF_OPTIMIZATION_BACKUP_ENERGY_START: user_input.get(
                        CONF_OPTIMIZATION_BACKUP_ENERGY_START,
                        DEFAULT_OPTIMIZATION_BACKUP_ENERGY_START,
                    ),
                    CONF_OPTIMIZATION_BACKUP_ENERGY_END: user_input.get(
                        CONF_OPTIMIZATION_BACKUP_ENERGY_END,
                        DEFAULT_OPTIMIZATION_BACKUP_ENERGY_END,
                    ),
                    CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP: _form_percent_to_ratio(
                        user_input.get(CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP),
                        1.0,
                    ),
                    CONF_OPTIMIZATION_ALLOW_GRID_CHARGE: user_input.get(
                        CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
                        True,
                    ),
                    CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS: (
                        initial_grid_charge_blackout_windows
                    ),
                    CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED: spread_export_enabled,
                    CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED: spread_import_enabled,
                    CONF_OPTIMIZATION_DISABLE_IDLE: disable_idle,
                    CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING: (
                        battery_efficiency_learning_enabled
                    ),
                    CONF_AMBER_FORECAST_CONFIDENCE_ENABLED: user_input.get(
                        CONF_AMBER_FORECAST_CONFIDENCE_ENABLED,
                        DEFAULT_AMBER_FORECAST_CONFIDENCE_ENABLED,
                    ) is True,
                    CONF_PROFIT_MAX_ENABLED: battery_goal_flags(user_input)[0],
                    CONF_COST_NEUTRAL_ENABLED: battery_goal_flags(user_input)[1],
                    CONF_DAILY_SUPPLY_CHARGE: max(
                        0.0,
                        float(
                            user_input.get(CONF_DAILY_SUPPLY_CHARGE, 0.0)
                            or 0.0
                        ),
                    ),
                    CONF_COST_NEUTRAL_DAILY_TARGET: (
                        parse_cost_neutral_daily_target(
                            user_input.get(CONF_COST_NEUTRAL_DAILY_TARGET)
                        )[1]
                    ),
                    CONF_CHARGE_BY_TIME_ENABLED: bool(
                        user_input.get(CONF_CHARGE_BY_TIME_ENABLED, False)
                    ),
                    CONF_CHARGE_BY_TIME_TARGET_TIME: user_input.get(
                        CONF_CHARGE_BY_TIME_TARGET_TIME,
                        DEFAULT_CHARGE_BY_TIME_TARGET_TIME,
                    ),
                    CONF_CHARGE_BY_TIME_TARGET_SOC: _form_percent_to_ratio(
                        user_input.get(CONF_CHARGE_BY_TIME_TARGET_SOC),
                        DEFAULT_CHARGE_BY_TIME_TARGET_SOC,
                    ),
                })
                self._ml_options[CONF_PROFIT_MAX_TARGET_TIME] = self._ml_options[
                    CONF_CHARGE_BY_TIME_TARGET_TIME
                ]
                self._ml_options[CONF_PROFIT_MAX_TARGET_SOC] = self._ml_options[
                    CONF_CHARGE_BY_TIME_TARGET_SOC
                ]
                max_grid_export_w = _form_optional_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W)
                )
                if max_grid_export_w is not None:
                    self._ml_options[CONF_OPTIMIZATION_MAX_GRID_EXPORT_W] = (
                        max_grid_export_w
                    )
            if is_solplanet:
                self._ml_options.update(solplanet_specs)
            # Proceed to battery connection setup
            return await self.async_step_battery_connection_profile_setup()

        opt_providers = _optimization_provider_options_for_battery(battery_system)
        schema_fields: dict[Any, Any] = {
            vol.Required(
                CONF_OPTIMIZATION_PROVIDER,
                default=OPT_PROVIDER_POWERSYNC,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in opt_providers.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_OPTIMIZATION_ENABLED,
                default=True,
            ): BooleanSelector(),
            vol.Required(
                CONF_OPTIMIZATION_AUTO_APPLY_RESERVE,
                default=False,
            ): BooleanSelector(),
            vol.Required(
                CONF_OPTIMIZATION_EV_INTEGRATION,
                default=False,
            ): BooleanSelector(),
            vol.Required(CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA, default=False): BooleanSelector(),
            vol.Optional(
                CONF_OPTIMIZATION_LOAD_ENTITY,
            ): EntitySelector(EntitySelectorConfig(domain="sensor")),
            vol.Optional(
                CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY,
            ): EntitySelector(EntitySelectorConfig(domain="sensor")),
            vol.Required(
                CONF_MONITORING_MODE,
                default=monitoring_locked,
            ): BooleanSelector(),
            vol.Required(
                CONF_OPTIMIZATION_BACKUP_RESERVE,
                default=int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=1,
                    unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )
            ),
            vol.Required(
                CONF_HARDWARE_BACKUP_RESERVE,
                default=int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=1,
                    unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )
            ),
            vol.Required(
                CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                **({} if is_solplanet else {"default": default_capacity_kwh}),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=200,
                    step=0.1,
                    unit_of_measurement="kWh",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_OPTIMIZATION_MAX_CHARGE_W,
                **({} if is_solplanet else {"default": default_charge_kw}),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.1,
                    max=50,
                    step=0.1,
                    unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_OPTIMIZATION_MAX_DISCHARGE_W,
                **({} if is_solplanet else {"default": default_discharge_kw}),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.1,
                    max=50,
                    step=0.1,
                    unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=0.1,
                    unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                        CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
                    ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=0.1,
                    unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
                default=True,
            ): BooleanSelector(),
            vol.Required(
                CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE,
                default=0,
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=200,
                    step=0.1,
                    unit_of_measurement="c/kWh",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_OPTIMIZATION_MIN_EXPORT_PRICE,
                default=DEFAULT_OPTIMIZATION_MIN_EXPORT_PRICE * 100,
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=500,
                    step=0.1,
                    unit_of_measurement="c/kWh",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_OPTIMIZATION_BACKUP_ENERGY_WH,
                default=DEFAULT_OPTIMIZATION_BACKUP_ENERGY_WH / 1000,
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=200,
                    step=0.1,
                    unit_of_measurement="kWh",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
                default=DEFAULT_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W / 1000,
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.1,
                    max=50,
                    step=0.1,
                    unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_OPTIMIZATION_BACKUP_ENERGY_START,
                default=DEFAULT_OPTIMIZATION_BACKUP_ENERGY_START,
            ): TimeSelector(),
            vol.Optional(
                CONF_OPTIMIZATION_BACKUP_ENERGY_END,
                default=DEFAULT_OPTIMIZATION_BACKUP_ENERGY_END,
            ): TimeSelector(),
            vol.Required(
                CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP,
                default=100,
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=1,
                    unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )
            ),
            vol.Optional(
                CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS,
                default="[]",
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
        }
        if not is_tesla:
            schema_fields.update({
                vol.Required(
                    CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED,
                    default=False,
                ): BooleanSelector(),
                vol.Required(
                    CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED,
                    default=False,
                ): BooleanSelector(),
            })
        schema_fields[
            vol.Required(
                CONF_OPTIMIZATION_DISABLE_IDLE,
                default=False,
            )
        ] = BooleanSelector()
        schema_fields[
            vol.Required(
                CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING,
                default=True,
            )
        ] = BooleanSelector()
        schema_fields.update({
            vol.Required(
                CONF_BATTERY_GOAL,
                default=BATTERY_GOAL_STANDARD,
            ): _battery_goal_selector(),
            vol.Required(
                CONF_DAILY_SUPPLY_CHARGE,
                default=0.0,
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.0,
                    max=500.0,
                    step=0.01,
                    unit_of_measurement=self._selector_unit("daily"),
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(CONF_COST_NEUTRAL_DAILY_TARGET): NumberSelector(
                NumberSelectorConfig(
                    min=0.0,
                    max=COST_NEUTRAL_DAILY_TARGET_MAX,
                    step=0.01,
                    unit_of_measurement=self._selector_unit("daily"),
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_CHARGE_BY_TIME_ENABLED,
                default=False,
            ): BooleanSelector(),
            vol.Required(
                CONF_CHARGE_BY_TIME_TARGET_TIME,
                default=DEFAULT_CHARGE_BY_TIME_TARGET_TIME,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Required(
                CONF_CHARGE_BY_TIME_TARGET_SOC,
                default=int(DEFAULT_CHARGE_BY_TIME_TARGET_SOC * 100),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=100,
                    step=1,
                    unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )
            ),
        })

        if self._selected_electricity_provider == "amber":
            schema_fields[vol.Optional(
                CONF_AMBER_FORECAST_CONFIDENCE_ENABLED,
                default=DEFAULT_AMBER_FORECAST_CONFIDENCE_ENABLED,
            )] = BooleanSelector()

        solplanet_spec_fields = {}
        if is_solplanet:
            spec_keys = {
                CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                CONF_OPTIMIZATION_MAX_CHARGE_W,
                CONF_OPTIMIZATION_MAX_DISCHARGE_W,
            }
            solplanet_spec_fields = {
                marker: schema_fields.pop(marker)
                for marker in list(schema_fields)
                if marker.schema in spec_keys
            }
        return self.async_show_form(
            step_id="ml_options",
            data_schema=vol.Schema({
                **solplanet_spec_fields,
                **_group_optimization_schema(schema_fields),
            }),
            errors=errors,
            description_placeholders={},
        )

    async def async_step_sigenergy_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle Sigenergy credential entry.

        Supports both plain password (recommended) and pre-encoded pass_enc (advanced).
        If plain password is provided, it's encoded automatically.
        """
        from .sigenergy_api import encode_sigenergy_password

        errors: dict[str, str] = {}

        if user_input is not None:
            username = user_input.get(CONF_SIGENERGY_USERNAME, "").strip()
            plain_password = user_input.get(CONF_SIGENERGY_PASSWORD, "").strip()
            pass_enc = user_input.get(CONF_SIGENERGY_PASS_ENC, "").strip()
            device_id = user_input.get(CONF_SIGENERGY_DEVICE_ID, "").strip()
            cloud_region = user_input.get(
                CONF_SIGENERGY_CLOUD_REGION,
                DEFAULT_SIGENERGY_CLOUD_REGION,
            )

            # Determine which password to use
            # Priority: pass_enc (explicit override) > password (encode it)
            if pass_enc:
                # Advanced user provided pre-encoded password
                final_pass_enc = pass_enc
            elif plain_password:
                # Normal user provided plain password - encode it
                final_pass_enc = encode_sigenergy_password(plain_password)
            else:
                final_pass_enc = ""

            if not username or not final_pass_enc:
                errors["base"] = "missing_credentials"
            elif device_id and (len(device_id) != 13 or not device_id.isdigit()):
                errors["base"] = "invalid_device_id"
            else:
                # Validate credentials
                validation_result = await validate_sigenergy_credentials(
                    self.hass, username, final_pass_enc, device_id, cloud_region
                )

                if validation_result["success"]:
                    self._sigenergy_data = {
                        CONF_SIGENERGY_USERNAME: username,
                        CONF_SIGENERGY_PASS_ENC: final_pass_enc,  # Always store encoded
                        CONF_SIGENERGY_DEVICE_ID: device_id,
                        CONF_SIGENERGY_CLOUD_REGION: cloud_region,
                        CONF_SIGENERGY_ACCESS_TOKEN: validation_result.get(
                            "access_token"
                        ),
                        CONF_SIGENERGY_REFRESH_TOKEN: validation_result.get(
                            "refresh_token"
                        ),
                        CONF_SIGENERGY_TOKEN_EXPIRES_AT: validation_result.get(
                            "expires_at"
                        ),
                    }
                    self._sigenergy_stations = validation_result.get("stations", [])
                    return await self.async_step_sigenergy_station()
                else:
                    errors["base"] = validation_result.get("error", "unknown")

        return self.async_show_form(
            step_id="sigenergy_credentials",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SIGENERGY_USERNAME): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Required(CONF_SIGENERGY_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(CONF_SIGENERGY_DEVICE_ID, default=""): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Required(
                        CONF_SIGENERGY_CLOUD_REGION,
                        default=DEFAULT_SIGENERGY_CLOUD_REGION,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in SIGENERGY_CLOUD_REGIONS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(CONF_SIGENERGY_PASS_ENC): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "credentials_help": "Enter your Sigenergy account password. Device ID is from browser dev tools.",
            },
        )

    async def async_step_sigenergy_station(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle Sigenergy station selection or manual entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            station_id = user_input.get(CONF_SIGENERGY_STATION_ID)
            if station_id:
                # Strip any whitespace
                station_id = str(station_id).strip()
                self._sigenergy_data[CONF_SIGENERGY_STATION_ID] = station_id
                tariff_station_id = getattr(
                    self, "_sigenergy_tariff_station_options", {}
                ).get(station_id)
                if tariff_station_id:
                    self._sigenergy_data[CONF_SIGENERGY_TARIFF_STATION_ID] = (
                        tariff_station_id
                    )
                    self._sigenergy_data[CONF_SIGENERGY_TARIFF_STATION_SOURCE_ID] = (
                        station_id
                    )
                # Go to Modbus connection configuration (required for energy data)
                return await self.async_step_sigenergy_modbus()
            else:
                errors["base"] = "no_station_selected"

        # Build station options from validated stations
        station_options = {}
        station_tariff_ids = {}
        try:
            from .sigenergy_api import extract_tariff_station_id
        except Exception:
            extract_tariff_station_id = None

        for station in self._sigenergy_stations:
            tariff_station_id = (
                extract_tariff_station_id(station)
                if extract_tariff_station_id
                else None
            )
            station_identifiers = [
                str(station.get(key) or "").strip()
                for key in (
                    "id",
                    "plantId",
                    "systemId",
                    "stationSn",
                    "stationSN",
                    "stationCode",
                    "stationId",
                    "station_id",
                    "stationID",
                )
            ]
            station_id = next(
                (
                    value
                    for value in station_identifiers
                    if value and not value.isdigit()
                ),
                None,
            )
            if not station_id:
                station_id = next((value for value in station_identifiers if value), "")
            if not station_id:
                continue
            station_name = (
                station.get("stationName")
                or station.get("name")
                or f"Station {station_id}"
            )
            station_options[station_id] = station_name
            if tariff_station_id:
                station_tariff_ids[station_id] = tariff_station_id
        self._sigenergy_tariff_station_options = station_tariff_ids

        # If no stations found via API, show manual entry form
        if not station_options:
            return self.async_show_form(
                step_id="sigenergy_station",
                data_schema=vol.Schema(
                    {
                        vol.Required(CONF_SIGENERGY_STATION_ID): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.TEXT)
                        ),
                    }
                ),
                errors=errors,
                description_placeholders={
                    "station_help": "Station list unavailable. Enter your Station ID manually. "
                    "To find it, ask SigenAI 'Tell me my SN code' in the Sigenergy app.",
                },
            )

        return self.async_show_form(
            step_id="sigenergy_station",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SIGENERGY_STATION_ID): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in station_options.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_sigenergy_modbus(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure Sigenergy Modbus connection (required for energy data)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            modbus_host = user_input.get(CONF_SIGENERGY_MODBUS_HOST, "").strip()
            if not modbus_host:
                errors["base"] = "modbus_host_required"
            else:
                self._sigenergy_data[CONF_SIGENERGY_MODBUS_HOST] = modbus_host
                self._sigenergy_data[CONF_SIGENERGY_MODBUS_PORT] = user_input.get(
                    CONF_SIGENERGY_MODBUS_PORT, DEFAULT_SIGENERGY_MODBUS_PORT
                )
                self._sigenergy_data[CONF_SIGENERGY_MODBUS_SLAVE_ID] = user_input.get(
                    CONF_SIGENERGY_MODBUS_SLAVE_ID, DEFAULT_SIGENERGY_MODBUS_SLAVE_ID
                )
                # Go directly to creating the entry (skip dc_curtailment)
                return self._create_final_entry()

        return self.async_show_form(
            step_id="sigenergy_modbus",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SIGENERGY_MODBUS_HOST): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Optional(
                        CONF_SIGENERGY_MODBUS_PORT,
                        default=DEFAULT_SIGENERGY_MODBUS_PORT,
                    ): NumberSelector(
                        NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
                    ),
                    vol.Optional(
                        CONF_SIGENERGY_MODBUS_SLAVE_ID,
                        default=DEFAULT_SIGENERGY_MODBUS_SLAVE_ID,
                    ): NumberSelector(
                        NumberSelectorConfig(min=0, max=247, step=1, mode=NumberSelectorMode.BOX)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_alphaess_modbus(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure AlphaESS Modbus TCP connection (primary control path).

        Default slave ID is 85 (0x55) — the AlphaESS factory default. We
        sanity-probe the connection by reading the battery SOC register (0102H)
        before accepting. Cloud credentials are optional and collected next.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            connection_type = user_input.get(
                CONF_ALPHAESS_CONNECTION_TYPE,
                getattr(self, "_battery_profile_data", {}).get(
                    CONF_ALPHAESS_CONNECTION_TYPE,
                    ALPHAESS_CONNECTION_MODBUS_CLOUD,
                ),
            )
            if connection_type == ALPHAESS_CONNECTION_CLOUD_ONLY:
                self._alphaess_data = {
                    CONF_ALPHAESS_CONNECTION_TYPE: ALPHAESS_CONNECTION_CLOUD_ONLY,
                    CONF_ALPHAESS_CLOUD_ENABLED: True,
                }
                return await self.async_step_alphaess_cloud()

            host = user_input.get(CONF_ALPHAESS_MODBUS_HOST, "").strip()
            port = user_input.get(CONF_ALPHAESS_MODBUS_PORT, DEFAULT_ALPHAESS_MODBUS_PORT)
            slave_id = user_input.get(
                CONF_ALPHAESS_MODBUS_SLAVE_ID, DEFAULT_ALPHAESS_MODBUS_SLAVE_ID
            )
            export_limit_kw = user_input.get(CONF_ALPHAESS_EXPORT_LIMIT_KW)
            dc_curtailment = user_input.get(CONF_ALPHAESS_DC_CURTAILMENT_ENABLED, False)

            if not host:
                errors["base"] = "alphaess_host_required"
            else:
                # Sanity-probe: try to read battery SOC (register 0x0102)
                from .inverters.alphaess import AlphaESSController
                controller = AlphaESSController(
                    host=host,
                    port=int(port),
                    slave_id=int(slave_id),
                    max_export_limit_kw=export_limit_kw,
                )
                try:
                    connected = await controller.connect()
                    if not connected:
                        errors["base"] = "alphaess_connection_failed"
                    else:
                        state = await controller.get_status()
                        if state.attributes is None or "battery_soc" not in state.attributes:
                            errors["base"] = "alphaess_no_data"
                finally:
                    try:
                        await controller.disconnect()
                    except Exception:
                        pass

                if not errors:
                    self._alphaess_data = {
                        CONF_ALPHAESS_CONNECTION_TYPE: ALPHAESS_CONNECTION_MODBUS_CLOUD,
                        CONF_ALPHAESS_MODBUS_HOST: host,
                        CONF_ALPHAESS_MODBUS_PORT: int(port),
                        CONF_ALPHAESS_MODBUS_SLAVE_ID: int(slave_id),
                        CONF_ALPHAESS_DC_CURTAILMENT_ENABLED: dc_curtailment,
                    }
                    if export_limit_kw is not None:
                        self._alphaess_data[CONF_ALPHAESS_EXPORT_LIMIT_KW] = float(
                            export_limit_kw
                        )
                    return await self.async_step_alphaess_cloud()

        return self.async_show_form(
            step_id="alphaess_modbus",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ALPHAESS_CONNECTION_TYPE,
                        default=getattr(self, "_battery_profile_data", {}).get(
                            CONF_ALPHAESS_CONNECTION_TYPE,
                            ALPHAESS_CONNECTION_MODBUS_CLOUD,
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=ALPHAESS_CONNECTION_MODBUS_CLOUD,
                                    label="Modbus control with optional cloud fallback",
                                ),
                                SelectOptionDict(
                                    value=ALPHAESS_CONNECTION_CLOUD_ONLY,
                                    label="AlphaESS Cloud monitoring only",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(CONF_ALPHAESS_MODBUS_HOST): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Optional(
                        CONF_ALPHAESS_MODBUS_PORT,
                        default=DEFAULT_ALPHAESS_MODBUS_PORT,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    vol.Optional(
                        CONF_ALPHAESS_MODBUS_SLAVE_ID,
                        default=DEFAULT_ALPHAESS_MODBUS_SLAVE_ID,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=255, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    vol.Optional(CONF_ALPHAESS_EXPORT_LIMIT_KW): NumberSelector(
                        NumberSelectorConfig(
                            min=0.0, max=100.0, step=0.1, mode=NumberSelectorMode.BOX,
                            unit_of_measurement="kW",
                        )
                    ),
                    vol.Optional(
                        CONF_ALPHAESS_DC_CURTAILMENT_ENABLED,
                        default=False,
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={
                "alphaess_help": (
                    "Connect to your AlphaESS inverter. Default slave ID is 85 "
                    "(0x55) — the AlphaESS factory default. Export limit is "
                    "optional; leave blank for unlimited."
                ),
                "alphaess_curtailment_warning": (
                    "⚠️ DC Curtailment requires Modbus curtailment to be enabled in "
                    "your AlphaESS firmware settings first. Without this, PowerSync "
                    "can write the export-limit register but the inverter will not "
                    "physically curtail PV. Enable it in the AlphaESS app under "
                    "Settings → Grid → Export Limit (or equivalent for your firmware "
                    "version) before turning this on. See the PowerSync wiki for details."
                ),
            },
        )

    async def async_step_alphaess_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure optional AlphaESS Cloud API (fallback when Modbus is down).

        Credentials are issued at https://open.alphaess.com. Leave blank to
        skip — Modbus alone is sufficient for full control.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            app_id = (user_input.get(CONF_ALPHAESS_CLOUD_APP_ID) or "").strip()
            app_secret = (user_input.get(CONF_ALPHAESS_CLOUD_APP_SECRET) or "").strip()
            serial = (user_input.get(CONF_ALPHAESS_CLOUD_SERIAL) or "").strip()

            cloud_only = self._alphaess_data.get(CONF_ALPHAESS_CONNECTION_TYPE) == (
                ALPHAESS_CONNECTION_CLOUD_ONLY
            )

            # Both empty = skip cloud entirely when Modbus remains available.
            if not app_id and not app_secret and not cloud_only:
                self._alphaess_data[CONF_ALPHAESS_CLOUD_ENABLED] = False
                return self._create_final_entry()

            if not app_id or not app_secret:
                errors["base"] = (
                    "alphaess_cloud_required" if cloud_only else "alphaess_cloud_partial"
                )
            else:
                from .alphaess_api import AlphaESSCloudClient
                client = AlphaESSCloudClient(
                    app_id=app_id, app_secret=app_secret, serial=serial
                )
                try:
                    ok, msg = await client.test_connection()
                    if not ok:
                        errors["base"] = "alphaess_cloud_invalid"
                        _LOGGER.warning("AlphaESS cloud validation failed: %s", msg)
                    else:
                        serial = client.serial
                finally:
                    try:
                        await client.close()
                    except Exception:
                        pass

                if not errors:
                    self._alphaess_data.update({
                        CONF_ALPHAESS_CLOUD_ENABLED: True,
                        CONF_ALPHAESS_CLOUD_APP_ID: app_id,
                        CONF_ALPHAESS_CLOUD_APP_SECRET: app_secret,
                        CONF_ALPHAESS_CLOUD_SERIAL: serial,
                    })
                    return self._create_final_entry()

        return self.async_show_form(
            step_id="alphaess_cloud",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_ALPHAESS_CLOUD_APP_ID): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Optional(CONF_ALPHAESS_CLOUD_APP_SECRET): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(CONF_ALPHAESS_CLOUD_SERIAL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "alphaess_cloud_help": (
                    "Get App ID + App Secret from https://open.alphaess.com. "
                    "Cloud-only mode provides telemetry and planning but cannot "
                    "send battery or inverter control commands. Credentials are "
                    "optional only when Modbus is configured."
                ),
            },
        )

    async def async_step_esy_sunhome(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select the upstream esy_sunhome companion integration entry.

        PowerSync bridges ESY Sunhome via the esy_sunhome integration which
        handles the ESY cloud MQTT connection. Install esy_sunhome from HACS
        first, configure it with your ESY app credentials, then return here.
        """
        esy_entries = self.hass.config_entries.async_entries("esy_sunhome")
        if not esy_entries:
            return self.async_abort(reason="esy_sunhome_not_installed")

        errors: dict[str, str] = {}

        if user_input is not None or len(esy_entries) == 1:
            if len(esy_entries) == 1:
                selected_entry_id = esy_entries[0].entry_id
            else:
                selected_entry_id = user_input.get(CONF_ESY_CONFIG_ENTRY_ID, "")

            esy_entry = self.hass.config_entries.async_get_entry(selected_entry_id)
            if not esy_entry or not esy_entry.data.get("device_id"):
                errors["base"] = "esy_sunhome_no_device"
            else:
                self._esy_sunhome_data = {CONF_ESY_CONFIG_ENTRY_ID: selected_entry_id}
                return self._create_final_entry()

        if not errors and len(esy_entries) > 1:
            entry_options = {e.entry_id: e.title or e.entry_id for e in esy_entries}
            return self.async_show_form(
                step_id="esy_sunhome",
                data_schema=vol.Schema({
                    vol.Required(CONF_ESY_CONFIG_ENTRY_ID): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in entry_options.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }),
                errors=errors,
            )

        return self.async_show_form(
            step_id="esy_sunhome",
            data_schema=vol.Schema({}),
            errors=errors,
        )

    async def async_step_solaredge(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure SolarEdge telemetry, battery dispatch, and curtailment.

        PowerSync reads SolarEdge Home battery telemetry from HA entities and
        uses writable HA storage-control entities for battery dispatch. Direct
        Modbus or entity fallback is used for active-power curtailment.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            host = (user_input.get(CONF_SOLAREDGE_HOST) or "").strip()
            port = int(user_input.get(CONF_SOLAREDGE_PORT, DEFAULT_SOLAREDGE_PORT))
            slave_id = int(
                user_input.get(CONF_SOLAREDGE_SLAVE_ID, DEFAULT_SOLAREDGE_SLAVE_ID)
            )
            rated_power_w = float(
                user_input.get(
                    CONF_SOLAREDGE_RATED_POWER_W, DEFAULT_SOLAREDGE_RATED_POWER_W
                )
            )
            entity_prefix = (
                user_input.get(CONF_SOLAREDGE_ENTITY_PREFIX) or ""
            ).strip()
            from .inverters.solaredge import (
                format_follower_unit_ids,
                parse_follower_unit_ids,
            )

            follower_unit_ids = str(
                user_input.get(CONF_SOLAREDGE_FOLLOWER_UNIT_IDS) or ""
            ).strip()
            if follower_unit_ids:
                try:
                    follower_unit_ids = format_follower_unit_ids(
                        parse_follower_unit_ids(
                            follower_unit_ids, primary_unit_id=slave_id
                        )
                    )
                except (TypeError, ValueError):
                    follower_unit_ids = ""
                    errors[CONF_SOLAREDGE_FOLLOWER_UNIT_IDS] = (
                        "solaredge_follower_unit_ids_invalid"
                    )

            if errors:
                pass
            elif rated_power_w <= 0:
                errors["base"] = "solaredge_rated_power_required"
            elif not host and not entity_prefix:
                errors["base"] = "solaredge_host_required"
            else:
                from .inverters.solaredge import SolarEdgeController

                controller = SolarEdgeController(
                    host=host,
                    port=port,
                    slave_id=slave_id,
                    rated_power_w=rated_power_w,
                    entity_prefix=entity_prefix,
                    hass=self.hass,
                    follower_unit_ids=follower_unit_ids,
                )
                try:
                    connected = await controller.connect()
                    if not connected:
                        errors["base"] = "solaredge_connect_failed"
                finally:
                    try:
                        await controller.disconnect()
                    except Exception:
                        pass

                if not errors:
                    self._solaredge_data = {
                        CONF_SOLAREDGE_HOST: host,
                        CONF_SOLAREDGE_PORT: port,
                        CONF_SOLAREDGE_SLAVE_ID: slave_id,
                        CONF_SOLAREDGE_RATED_POWER_W: rated_power_w,
                        CONF_SOLAREDGE_FOLLOWER_UNIT_IDS: follower_unit_ids,
                        CONF_SOLAREDGE_ENTITY_PREFIX: entity_prefix,
                        CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED: user_input.get(
                            CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED, False
                        ),
                    }
                    return self._create_final_entry()

        current_solaredge = user_input or self._solaredge_data

        return self.async_show_form(
            step_id="solaredge",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SOLAREDGE_HOST,
                        default=current_solaredge.get(CONF_SOLAREDGE_HOST, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SOLAREDGE_PORT,
                        default=current_solaredge.get(
                            CONF_SOLAREDGE_PORT, DEFAULT_SOLAREDGE_PORT
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_SOLAREDGE_SLAVE_ID,
                        default=current_solaredge.get(
                            CONF_SOLAREDGE_SLAVE_ID, DEFAULT_SOLAREDGE_SLAVE_ID
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=247, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_SOLAREDGE_RATED_POWER_W,
                        default=current_solaredge.get(
                            CONF_SOLAREDGE_RATED_POWER_W,
                            DEFAULT_SOLAREDGE_RATED_POWER_W,
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=100000, step=1, unit_of_measurement="W",
                        mode=NumberSelectorMode.BOX,
                    )),
                    # Suggested, not default: a cleared field must stay cleared.
                    vol.Optional(
                        CONF_SOLAREDGE_FOLLOWER_UNIT_IDS,
                        description={"suggested_value": str(current_solaredge.get(
                            CONF_SOLAREDGE_FOLLOWER_UNIT_IDS, ""
                        ) or "")},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SOLAREDGE_ENTITY_PREFIX,
                        default=current_solaredge.get(
                            CONF_SOLAREDGE_ENTITY_PREFIX, ""
                        ),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED,
                        default=current_solaredge.get(
                            CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED, False
                        ),
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
        )

    async def async_step_anker_solix(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure Anker Solix direct Modbus or HA integration bridge."""
        errors: dict[str, str] = {}

        if user_input is not None:
            connection_type = user_input.get(
                CONF_ANKER_SOLIX_CONNECTION_TYPE,
                ANKER_SOLIX_CONNECTION_MODBUS,
            )
            capacity_kwh = float(
                user_input.get(
                    CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
                    DEFAULT_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
                )
            )
            max_charge_kw = float(
                user_input.get(
                    CONF_ANKER_SOLIX_MAX_CHARGE_KW,
                    DEFAULT_ANKER_SOLIX_MAX_CHARGE_KW,
                )
            )
            max_discharge_kw = float(
                user_input.get(
                    CONF_ANKER_SOLIX_MAX_DISCHARGE_KW,
                    DEFAULT_ANKER_SOLIX_MAX_DISCHARGE_KW,
                )
            )
            data = {
                CONF_ANKER_SOLIX_CONNECTION_TYPE: connection_type,
                CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH: capacity_kwh,
                CONF_ANKER_SOLIX_MAX_CHARGE_KW: max_charge_kw,
                CONF_ANKER_SOLIX_MAX_DISCHARGE_KW: max_discharge_kw,
            }

            try:
                if connection_type == ANKER_SOLIX_CONNECTION_MODBUS:
                    host = (
                        user_input.get(CONF_ANKER_SOLIX_MODBUS_HOST) or ""
                    ).strip()
                    port = int(
                        user_input.get(
                            CONF_ANKER_SOLIX_MODBUS_PORT,
                            DEFAULT_ANKER_SOLIX_MODBUS_PORT,
                        )
                    )
                    slave_id = int(
                        user_input.get(
                            CONF_ANKER_SOLIX_MODBUS_SLAVE_ID,
                            DEFAULT_ANKER_SOLIX_MODBUS_SLAVE_ID,
                        )
                    )
                    if not host:
                        errors["base"] = "anker_solix_host_required"
                    else:
                        from .inverters.anker_solix import AnkerSolixX1ModbusController

                        controller = AnkerSolixX1ModbusController(
                            host=host,
                            port=port,
                            slave_id=slave_id,
                            battery_capacity_kwh=capacity_kwh,
                            max_charge_kw=max_charge_kw,
                            max_discharge_kw=max_discharge_kw,
                        )
                        try:
                            if not await controller.connect():
                                errors["base"] = "cannot_connect"
                        finally:
                            await controller.disconnect()
                        data.update(
                            {
                                CONF_ANKER_SOLIX_MODBUS_HOST: host,
                                CONF_ANKER_SOLIX_MODBUS_PORT: port,
                                CONF_ANKER_SOLIX_MODBUS_SLAVE_ID: slave_id,
                            }
                        )
                else:
                    domain = (
                        "anker_solix_official"
                        if connection_type == ANKER_SOLIX_CONNECTION_OFFICIAL_HA
                        else "anker_solix"
                    )
                    anker_entries = self.hass.config_entries.async_entries(domain)
                    if not anker_entries:
                        errors["base"] = "anker_solix_ha_not_installed"
                    else:
                        selected_entry_id = getattr(
                            self,
                            "_battery_profile_data",
                            {},
                        ).get(CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID, "")
                        if not selected_entry_id:
                            selected_entry_id = (
                                anker_entries[0].entry_id
                                if len(anker_entries) == 1
                                else user_input.get(
                                    CONF_ANKER_SOLIX_CONFIG_ENTRY_ID,
                                    "",
                                )
                            )
                        entity_prefix = (
                            user_input.get(CONF_ANKER_SOLIX_ENTITY_PREFIX) or ""
                        ).strip()
                        from .inverters.anker_solix import AnkerSolixEntityController

                        controller = AnkerSolixEntityController(
                            self.hass,
                            integration_domain=domain,
                            config_entry_id=selected_entry_id,
                            entity_prefix=entity_prefix,
                            battery_capacity_kwh=capacity_kwh,
                            max_charge_kw=max_charge_kw,
                            max_discharge_kw=max_discharge_kw,
                        )
                        await controller.connect()
                        data.update(
                            {
                                CONF_ANKER_SOLIX_CONFIG_ENTRY_ID: selected_entry_id,
                                CONF_ANKER_SOLIX_ENTITY_PREFIX: entity_prefix,
                            }
                        )
            except Exception as exc:
                _LOGGER.debug("Anker Solix setup validation failed: %s", exc)
                errors["base"] = "cannot_connect"

            if not errors:
                self._anker_solix_data = data
                return self._create_final_entry()

        current = user_input or {
            **getattr(self, "_battery_profile_data", {}),
            **getattr(self, "_anker_solix_data", {}),
        }
        connection_type = current.get(
            CONF_ANKER_SOLIX_CONNECTION_TYPE,
            ANKER_SOLIX_CONNECTION_MODBUS,
        )
        schema_fields: dict[Any, Any] = {
            vol.Required(
                CONF_ANKER_SOLIX_CONNECTION_TYPE,
                default=connection_type,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in ANKER_SOLIX_CONNECTION_TYPES.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        }

        if connection_type == ANKER_SOLIX_CONNECTION_MODBUS:
            schema_fields[
                vol.Required(
                    CONF_ANKER_SOLIX_MODBUS_HOST,
                    default=current.get(CONF_ANKER_SOLIX_MODBUS_HOST, ""),
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
            schema_fields[
                vol.Required(
                    CONF_ANKER_SOLIX_MODBUS_PORT,
                    default=current.get(
                        CONF_ANKER_SOLIX_MODBUS_PORT,
                        DEFAULT_ANKER_SOLIX_MODBUS_PORT,
                    ),
                )
            ] = NumberSelector(
                NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
            )
            schema_fields[
                vol.Required(
                    CONF_ANKER_SOLIX_MODBUS_SLAVE_ID,
                    default=current.get(
                        CONF_ANKER_SOLIX_MODBUS_SLAVE_ID,
                        DEFAULT_ANKER_SOLIX_MODBUS_SLAVE_ID,
                    ),
                )
            ] = NumberSelector(
                NumberSelectorConfig(min=1, max=247, step=1, mode=NumberSelectorMode.BOX)
            )
        else:
            domain = (
                "anker_solix_official"
                if connection_type == ANKER_SOLIX_CONNECTION_OFFICIAL_HA
                else "anker_solix"
            )
            anker_entries = self.hass.config_entries.async_entries(domain)
            if len(anker_entries) > 1:
                schema_fields[
                    vol.Required(
                        CONF_ANKER_SOLIX_CONFIG_ENTRY_ID,
                        default=current.get(CONF_ANKER_SOLIX_CONFIG_ENTRY_ID, ""),
                    )
                ] = SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=e.entry_id, label=e.title or e.entry_id)
                            for e in anker_entries
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            schema_fields[
                vol.Optional(
                    CONF_ANKER_SOLIX_ENTITY_PREFIX,
                    default=current.get(CONF_ANKER_SOLIX_ENTITY_PREFIX, ""),
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

        schema_fields[
            vol.Required(
                CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
                default=current.get(
                    CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
                    DEFAULT_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
                ),
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=1,
                max=200,
                step=0.1,
                unit_of_measurement="kWh",
                mode=NumberSelectorMode.BOX,
            )
        )
        schema_fields[
            vol.Required(
                CONF_ANKER_SOLIX_MAX_CHARGE_KW,
                default=current.get(
                    CONF_ANKER_SOLIX_MAX_CHARGE_KW,
                    DEFAULT_ANKER_SOLIX_MAX_CHARGE_KW,
                ),
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=0.1,
                max=50,
                step=0.1,
                unit_of_measurement="kW",
                mode=NumberSelectorMode.BOX,
            )
        )
        schema_fields[
            vol.Required(
                CONF_ANKER_SOLIX_MAX_DISCHARGE_KW,
                default=current.get(
                    CONF_ANKER_SOLIX_MAX_DISCHARGE_KW,
                    DEFAULT_ANKER_SOLIX_MAX_DISCHARGE_KW,
                ),
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=0.1,
                max=50,
                step=0.1,
                unit_of_measurement="kW",
                mode=NumberSelectorMode.BOX,
            )
        )

        return self.async_show_form(
            step_id="anker_solix",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
        )

    async def async_step_solax_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure Solax Hybrid connection via the solax_modbus integration.

        PowerSync bridges through the wills106/homeassistant-solax-modbus entities.
        Install the solax_modbus integration from HACS first, then return here.
        """
        from .inverters.solax_battery import SolaxBatteryController

        solax_entries = self.hass.config_entries.async_entries("solax_modbus")
        if not solax_entries:
            return self.async_abort(reason="solax_not_installed")

        errors: dict[str, str] = {}
        description_placeholders: dict[str, str] = {}

        if user_input is not None:
            if len(solax_entries) == 1:
                selected_entry_id = solax_entries[0].entry_id
            else:
                selected_entry_id = user_input.get(CONF_SOLAX_CONFIG_ENTRY_ID, "")
            capacity_kwh = user_input.get(CONF_SOLAX_BATTERY_CAPACITY_KWH, DEFAULT_SOLAX_BATTERY_CAPACITY_KWH)
            nominal_v = user_input.get(CONF_SOLAX_BATTERY_NOMINAL_V, DEFAULT_SOLAX_BATTERY_NOMINAL_V)
            max_charge_a = user_input.get(CONF_SOLAX_MAX_CHARGE_CURRENT_A, DEFAULT_SOLAX_MAX_CHARGE_CURRENT_A)
            max_discharge_a = user_input.get(CONF_SOLAX_MAX_DISCHARGE_CURRENT_A, DEFAULT_SOLAX_MAX_DISCHARGE_CURRENT_A)
            entity_prefix = (user_input.get(CONF_SOLAX_ENTITY_PREFIX) or "").strip()

            try:
                ctrl = SolaxBatteryController(
                    self.hass,
                    entity_prefix=entity_prefix,
                    solax_entry_id=selected_entry_id,
                    battery_nominal_v=float(nominal_v),
                    max_charge_current_a=float(max_charge_a),
                    max_discharge_current_a=float(max_discharge_a),
                )
                await ctrl.connect()
                self._solax_data = {
                    CONF_SOLAX_CONFIG_ENTRY_ID: selected_entry_id,
                    CONF_SOLAX_BATTERY_CAPACITY_KWH: float(capacity_kwh),
                    CONF_SOLAX_BATTERY_NOMINAL_V: float(nominal_v),
                    CONF_SOLAX_MAX_CHARGE_CURRENT_A: float(max_charge_a),
                    CONF_SOLAX_MAX_DISCHARGE_CURRENT_A: float(max_discharge_a),
                }
                if entity_prefix:
                    self._solax_data[CONF_SOLAX_ENTITY_PREFIX] = entity_prefix
                return self._create_final_entry()
            except ValueError as exc:
                msg = str(exc)
                if "solax_missing_entities:" in msg:
                    missing_list = msg.split(":", 1)[1]
                    _LOGGER.warning("Solax setup: missing entities: %s", missing_list)
                    errors["base"] = "solax_missing_entities"
                    first_missing = missing_list.split(",")[0].strip()
                    description_placeholders["first_missing"] = first_missing
                else:
                    errors["base"] = "solax_connect_failed"
            except Exception as exc:
                _LOGGER.error("Solax setup error: %s", exc)
                errors["base"] = "solax_connect_failed"

        if len(solax_entries) == 1:
            data_schema = vol.Schema({
                vol.Required(CONF_SOLAX_BATTERY_CAPACITY_KWH, default=DEFAULT_SOLAX_BATTERY_CAPACITY_KWH): NumberSelector(
                    NumberSelectorConfig(min=1, max=100, step=0.1, mode=NumberSelectorMode.BOX, unit_of_measurement="kWh")
                ),
                vol.Required(CONF_SOLAX_BATTERY_NOMINAL_V, default=DEFAULT_SOLAX_BATTERY_NOMINAL_V): NumberSelector(
                    NumberSelectorConfig(min=24, max=500, step=0.1, mode=NumberSelectorMode.BOX, unit_of_measurement="V")
                ),
                vol.Required(CONF_SOLAX_MAX_CHARGE_CURRENT_A, default=DEFAULT_SOLAX_MAX_CHARGE_CURRENT_A): NumberSelector(
                    NumberSelectorConfig(min=1, max=200, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="A")
                ),
                vol.Required(CONF_SOLAX_MAX_DISCHARGE_CURRENT_A, default=DEFAULT_SOLAX_MAX_DISCHARGE_CURRENT_A): NumberSelector(
                    NumberSelectorConfig(min=1, max=200, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="A")
                ),
                vol.Optional(CONF_SOLAX_ENTITY_PREFIX, default=""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
            })
        else:
            entry_options = {e.entry_id: e.title or e.entry_id for e in solax_entries}
            data_schema = vol.Schema({
                vol.Required(CONF_SOLAX_CONFIG_ENTRY_ID): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in entry_options.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_SOLAX_BATTERY_CAPACITY_KWH, default=DEFAULT_SOLAX_BATTERY_CAPACITY_KWH): NumberSelector(
                    NumberSelectorConfig(min=1, max=100, step=0.1, mode=NumberSelectorMode.BOX, unit_of_measurement="kWh")
                ),
                vol.Required(CONF_SOLAX_BATTERY_NOMINAL_V, default=DEFAULT_SOLAX_BATTERY_NOMINAL_V): NumberSelector(
                    NumberSelectorConfig(min=24, max=500, step=0.1, mode=NumberSelectorMode.BOX, unit_of_measurement="V")
                ),
                vol.Required(CONF_SOLAX_MAX_CHARGE_CURRENT_A, default=DEFAULT_SOLAX_MAX_CHARGE_CURRENT_A): NumberSelector(
                    NumberSelectorConfig(min=1, max=200, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="A")
                ),
                vol.Required(CONF_SOLAX_MAX_DISCHARGE_CURRENT_A, default=DEFAULT_SOLAX_MAX_DISCHARGE_CURRENT_A): NumberSelector(
                    NumberSelectorConfig(min=1, max=200, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="A")
                ),
                vol.Optional(CONF_SOLAX_ENTITY_PREFIX, default=""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
            })

        return self.async_show_form(
            step_id="solax_battery",
            data_schema=data_schema,
            errors=errors,
            description_placeholders=description_placeholders or None,
        )

    async def async_step_saj_h2_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure SAJ H2 bridge via the saj_h2_modbus integration."""
        from .inverters.saj_h2 import SajH2BatteryController

        saj_entries = self.hass.config_entries.async_entries("saj_h2_modbus")
        if not saj_entries:
            return self.async_abort(reason="saj_h2_not_installed")

        errors: dict[str, str] = {}

        if user_input is not None:
            if len(saj_entries) == 1:
                selected_entry_id = saj_entries[0].entry_id
            else:
                selected_entry_id = user_input.get(CONF_SAJ_CONFIG_ENTRY_ID, "")

            capacity_kwh = user_input.get(
                CONF_SAJ_BATTERY_CAPACITY_KWH,
                DEFAULT_SAJ_BATTERY_CAPACITY_KWH,
            )
            inverter_rated_kw = user_input.get(
                CONF_SAJ_INVERTER_RATED_KW,
                DEFAULT_SAJ_INVERTER_RATED_KW,
            )

            try:
                ctrl = SajH2BatteryController(
                    self.hass,
                    saj_entry_id=selected_entry_id,
                    battery_capacity_kwh=float(capacity_kwh),
                    inverter_rated_kw=float(inverter_rated_kw),
                )
                await ctrl.connect()
                self._saj_h2_data = {
                    CONF_SAJ_CONFIG_ENTRY_ID: selected_entry_id,
                    CONF_SAJ_BATTERY_CAPACITY_KWH: float(capacity_kwh),
                    CONF_SAJ_INVERTER_RATED_KW: float(inverter_rated_kw),
                }
                return self._create_final_entry()
            except ValueError as exc:
                if "saj_missing_entities:" in str(exc):
                    errors["base"] = "saj_missing_entities"
                else:
                    errors["base"] = "saj_connect_failed"
            except Exception as exc:
                _LOGGER.error("SAJ H2 setup error: %s", exc)
                errors["base"] = "saj_connect_failed"

        if len(saj_entries) == 1:
            data_schema = vol.Schema(
                {
                    vol.Required(
                        CONF_SAJ_BATTERY_CAPACITY_KWH,
                        default=DEFAULT_SAJ_BATTERY_CAPACITY_KWH,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=100,
                            step=0.1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="kWh",
                        )
                    ),
                    vol.Required(
                        CONF_SAJ_INVERTER_RATED_KW,
                        default=DEFAULT_SAJ_INVERTER_RATED_KW,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=50,
                            step=0.5,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="kW",
                        )
                    ),
                }
            )
        else:
            entry_options = {e.entry_id: e.title or e.entry_id for e in saj_entries}
            data_schema = vol.Schema(
                {
                    vol.Required(CONF_SAJ_CONFIG_ENTRY_ID): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in entry_options.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_SAJ_BATTERY_CAPACITY_KWH,
                        default=DEFAULT_SAJ_BATTERY_CAPACITY_KWH,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=100,
                            step=0.1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="kWh",
                        )
                    ),
                    vol.Required(
                        CONF_SAJ_INVERTER_RATED_KW,
                        default=DEFAULT_SAJ_INVERTER_RATED_KW,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=50,
                            step=0.5,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="kW",
                        )
                    ),
                }
            )

        return self.async_show_form(
            step_id="saj_h2_battery",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_fronius_reserva_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure Fronius GEN24 storage bridge via the fronius_modbus integration."""
        from .inverters.fronius_reserva import FroniusReservaBatteryController

        fronius_entries = self.hass.config_entries.async_entries("fronius_modbus")
        if not fronius_entries:
            return self.async_abort(reason="fronius_reserva_not_installed")

        errors: dict[str, str] = {}
        description_placeholders: dict[str, str] = {}

        if user_input is not None:
            if len(fronius_entries) == 1:
                selected_entry_id = fronius_entries[0].entry_id
            else:
                selected_entry_id = user_input.get(CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID, "")

            capacity_kwh = user_input.get(
                CONF_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
                DEFAULT_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
            )
            max_charge_kw = user_input.get(
                CONF_FRONIUS_RESERVA_MAX_CHARGE_KW,
                DEFAULT_FRONIUS_RESERVA_MAX_CHARGE_KW,
            )
            max_discharge_kw = user_input.get(
                CONF_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
                DEFAULT_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
            )

            try:
                ctrl = FroniusReservaBatteryController(
                    self.hass,
                    fronius_entry_id=selected_entry_id,
                    battery_capacity_kwh=float(capacity_kwh),
                    max_charge_kw=float(max_charge_kw),
                    max_discharge_kw=float(max_discharge_kw),
                )
                await ctrl.connect()
                self._fronius_reserva_data = {
                    CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID: selected_entry_id,
                    CONF_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH: float(capacity_kwh),
                    CONF_FRONIUS_RESERVA_MAX_CHARGE_KW: float(max_charge_kw),
                    CONF_FRONIUS_RESERVA_MAX_DISCHARGE_KW: float(max_discharge_kw),
                }
                return self._create_final_entry()
            except ValueError as exc:
                msg = str(exc)
                if "fronius_reserva_missing_entities:" in msg:
                    missing_list = msg.split(":", 1)[1]
                    errors["base"] = "fronius_reserva_missing_entities"
                    description_placeholders["first_missing"] = missing_list.split(",")[0].strip()
                else:
                    errors["base"] = "fronius_reserva_connect_failed"
            except Exception as exc:
                _LOGGER.error("Fronius GEN24 storage setup error: %s", exc)
                errors["base"] = "fronius_reserva_connect_failed"

        schema_fields: dict[Any, Any] = {}
        if len(fronius_entries) > 1:
            entry_options = {e.entry_id: e.title or e.entry_id for e in fronius_entries}
            schema_fields[
                vol.Required(CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID)
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in entry_options.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

        schema_fields[
            vol.Required(
                CONF_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
                default=DEFAULT_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=1,
                max=100,
                step=0.1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="kWh",
            )
        )
        schema_fields[
            vol.Required(
                CONF_FRONIUS_RESERVA_MAX_CHARGE_KW,
                default=DEFAULT_FRONIUS_RESERVA_MAX_CHARGE_KW,
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=0.1,
                max=50,
                step=0.1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="kW",
            )
        )
        schema_fields[
            vol.Required(
                CONF_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
                default=DEFAULT_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=0.1,
                max=50,
                step=0.1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="kW",
            )
        )

        return self.async_show_form(
            step_id="fronius_reserva_battery",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders=description_placeholders or None,
        )

    async def async_step_solplanet_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure the Solplanet HA bridge and validate its entity set."""
        solplanet_entries = self.hass.config_entries.async_entries("solplanet")
        if not solplanet_entries:
            return self.async_abort(reason="solplanet_not_installed")

        source_entry_id = str(
            getattr(self, "_battery_profile_data", {}).get(
                CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID, ""
            )
        )
        selected_entry = self.hass.config_entries.async_get_entry(source_entry_id)
        if selected_entry is None or selected_entry.domain != "solplanet":
            return self.async_abort(reason="solplanet_not_installed")

        errors: dict[str, str] = {}
        description_placeholders: dict[str, str] = {}
        if user_input is not None:
            inverter_ac_limit_kw = float(
                user_input.get(
                    CONF_SOLPLANET_INVERTER_AC_LIMIT_KW,
                    DEFAULT_SOLPLANET_INVERTER_AC_LIMIT_KW,
                )
            )
            efficiency_percent = float(
                user_input.get(
                    CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                    DEFAULT_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                )
            )
            capacity_kwh = self._ml_options[CONF_OPTIMIZATION_BATTERY_CAPACITY_WH] / 1000
            max_charge_kw = inverter_ac_limit_kw
            max_discharge_kw = inverter_ac_limit_kw
            try:
                from .inverters.solplanet import SolplanetBatteryController

                await SolplanetBatteryController(
                    self.hass,
                    config_entry_id=source_entry_id,
                    battery_capacity_kwh=capacity_kwh,
                    max_charge_kw=max_charge_kw,
                    max_discharge_kw=max_discharge_kw,
                    inverter_ac_limit_kw=inverter_ac_limit_kw,
                ).connect()
                self._solplanet_data = {
                    CONF_SOLPLANET_CONFIG_ENTRY_ID: source_entry_id,
                    CONF_SOLPLANET_BATTERY_CAPACITY_KWH: capacity_kwh,
                    CONF_SOLPLANET_INVERTER_AC_LIMIT_KW: inverter_ac_limit_kw,
                    CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT: efficiency_percent,
                    CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT: user_input.get(
                        CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                        DEFAULT_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                    ),
                }
                return self._create_final_entry()
            except ValueError as exc:
                msg = str(exc)
                if "solplanet_missing_entities:" in msg:
                    errors["base"] = "solplanet_missing_entities"
                    description_placeholders["first_missing"] = msg.split(":", 1)[1].split(",")[0]
                elif "solplanet_schedule_service_unavailable" in msg:
                    errors["base"] = "solplanet_schedule_service_unavailable"
                else:
                    errors["base"] = "solplanet_connect_failed"
            except Exception as exc:
                _LOGGER.error("Solplanet battery setup error: %s", exc)
                errors["base"] = "solplanet_connect_failed"

        return self.async_show_form(
            step_id="solplanet_battery",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SOLPLANET_INVERTER_AC_LIMIT_KW,
                        default=DEFAULT_SOLPLANET_INVERTER_AC_LIMIT_KW,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=250,
                            step=0.1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="kW",
                        )
                    ),
                    vol.Required(
                        CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                        default=DEFAULT_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=50,
                            max=100,
                            step=0.1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="%",
                        )
                    ),
                    vol.Required(
                        CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                        default=DEFAULT_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders=description_placeholders or None,
        )

    async def async_step_neovolt_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure Neovolt bridge via the upstream neovolt integration."""
        from .inverters.neovolt import NeovoltFleetBatteryController

        neovolt_entries = self.hass.config_entries.async_entries("neovolt")
        if not neovolt_entries:
            return self.async_abort(reason="neovolt_not_installed")

        errors: dict[str, str] = {}

        if user_input is not None:
            if len(neovolt_entries) == 1:
                selected_entry_ids = [neovolt_entries[0].entry_id]
            else:
                selected_entry_ids = _normalize_neovolt_entry_ids(
                    user_input.get(CONF_NEOVOLT_CONFIG_ENTRY_IDS),
                    user_input.get(CONF_NEOVOLT_CONFIG_ENTRY_ID),
                )

            max_charge_kw = user_input.get(
                CONF_NEOVOLT_MAX_CHARGE_KW,
                DEFAULT_NEOVOLT_MAX_CHARGE_KW,
            )
            max_discharge_kw = user_input.get(
                CONF_NEOVOLT_MAX_DISCHARGE_KW,
                DEFAULT_NEOVOLT_MAX_DISCHARGE_KW,
            )
            surplus_balancer_mode = user_input.get(
                CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                DEFAULT_NEOVOLT_SURPLUS_BALANCER_MODE,
            )
            soc_balance_tolerance = user_input.get(
                CONF_NEOVOLT_SOC_BALANCE_TOLERANCE,
                DEFAULT_NEOVOLT_SOC_BALANCE_TOLERANCE,
            )

            try:
                battery_capacities_text = _normalize_neovolt_capacities_text(
                    user_input.get(CONF_NEOVOLT_BATTERY_CAPACITIES_KWH)
                )
                battery_capacities_kwh = _parse_neovolt_capacities_kwh(
                    battery_capacities_text,
                    len(selected_entry_ids),
                )
                ctrl = NeovoltFleetBatteryController(
                    self.hass,
                    neovolt_entry_ids=selected_entry_ids,
                    max_charge_kw=float(max_charge_kw),
                    max_discharge_kw=float(max_discharge_kw),
                    surplus_balancer_mode=str(surplus_balancer_mode),
                    soc_balance_tolerance_pct=float(soc_balance_tolerance),
                    battery_capacities_kwh=battery_capacities_kwh,
                )
                await ctrl.connect()
                self._neovolt_data = {
                    CONF_NEOVOLT_CONFIG_ENTRY_ID: selected_entry_ids[0],
                    CONF_NEOVOLT_CONFIG_ENTRY_IDS: selected_entry_ids,
                    CONF_NEOVOLT_MAX_CHARGE_KW: float(max_charge_kw),
                    CONF_NEOVOLT_MAX_DISCHARGE_KW: float(max_discharge_kw),
                    CONF_NEOVOLT_BATTERY_CAPACITIES_KWH: battery_capacities_kwh,
                    CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW: battery_capacities_text,
                    CONF_NEOVOLT_SURPLUS_BALANCER_MODE: str(surplus_balancer_mode),
                    CONF_NEOVOLT_SOC_BALANCE_TOLERANCE: float(soc_balance_tolerance),
                }
                return self._create_final_entry()
            except ValueError as exc:
                if "capacity_" in str(exc):
                    errors["base"] = "neovolt_capacity_invalid"
                elif "neovolt_missing_entities:" in str(exc):
                    errors["base"] = "neovolt_missing_entities"
                else:
                    errors["base"] = "neovolt_connect_failed"
            except Exception as exc:
                _LOGGER.error("Neovolt setup error: %s", exc)
                errors["base"] = "neovolt_connect_failed"

        schema_fields: dict[Any, Any] = {}
        if len(neovolt_entries) > 1:
            entry_options = {e.entry_id: e.title or e.entry_id for e in neovolt_entries}
            schema_fields[
                vol.Required(
                    CONF_NEOVOLT_CONFIG_ENTRY_IDS,
                    default=list(entry_options),
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in entry_options.items()
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

        schema_fields[
            vol.Required(
                CONF_NEOVOLT_MAX_CHARGE_KW,
                default=DEFAULT_NEOVOLT_MAX_CHARGE_KW,
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=0.5,
                max=50,
                step=0.1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="kW",
            )
        )
        schema_fields[
            vol.Required(
                CONF_NEOVOLT_MAX_DISCHARGE_KW,
                default=DEFAULT_NEOVOLT_MAX_DISCHARGE_KW,
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=0.5,
                max=50,
                step=0.1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="kW",
            )
        )
        schema_fields[
            vol.Optional(
                CONF_NEOVOLT_BATTERY_CAPACITIES_KWH,
                default="",
            )
        ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        schema_fields[
            vol.Required(
                CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                default=DEFAULT_NEOVOLT_SURPLUS_BALANCER_MODE,
            )
        ] = SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=mode, label=mode.title())
                    for mode in NEOVOLT_SURPLUS_BALANCER_MODES
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
        schema_fields[
            vol.Required(
                CONF_NEOVOLT_SOC_BALANCE_TOLERANCE,
                default=DEFAULT_NEOVOLT_SOC_BALANCE_TOLERANCE,
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=1,
                max=30,
                step=1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="%",
            )
        )

        return self.async_show_form(
            step_id="neovolt_battery",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
        )

    async def async_step_sungrow(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure Sungrow Modbus TCP connection."""
        errors: dict[str, str] = {}

        if user_input is not None:
            connection_type = user_input.get(
                CONF_SUNGROW_CONNECTION_TYPE,
                getattr(self, "_battery_profile_data", {}).get(
                    CONF_SUNGROW_CONNECTION_TYPE,
                    SUNGROW_CONNECTION_DIRECT,
                ),
            )
            host = user_input.get(CONF_SUNGROW_HOST, "").strip()
            default_port = (
                DEFAULT_SUNGROW_IHOMEMANAGER_PORT
                if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER
                else DEFAULT_SUNGROW_PORT
            )
            port = user_input.get(CONF_SUNGROW_PORT, default_port)
            slave_id = user_input.get(CONF_SUNGROW_SLAVE_ID, DEFAULT_SUNGROW_SLAVE_ID)

            native_settings = {}
            if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE:
                native_error = await validate_sungrow_native_connection(self.hass, user_input, check_inverter=False)
                if native_error:
                    errors["base"] = native_error
                else:
                    from .sungrow_ihomemanager_config import native_connection_settings
                    native_settings = native_connection_settings(user_input)

            if not host:
                errors["base"] = "sungrow_host_required"
            elif (
                connection_type == SUNGROW_CONNECTION_IHOMEMANAGER
                and int(port) not in (503, 504)
            ):
                errors["base"] = "sungrow_ihomemanager_plaintext_port_required"
            elif not errors:
                # Test Modbus connection
                test_result = await test_sungrow_connection(
                    self.hass, host, port, slave_id
                )

                if test_result["success"]:
                    # Store Sungrow configuration
                    self._sungrow_data = {
                        CONF_SUNGROW_CONNECTION_TYPE: connection_type,
                        CONF_SUNGROW_HOST: host,
                        CONF_SUNGROW_PORT: port,
                        CONF_SUNGROW_SLAVE_ID: slave_id,
                    }
                    self._sungrow_data.update(native_settings)
                    profile_id = {SUNGROW_CONNECTION_DIRECT: "sungrow_direct",
                                  SUNGROW_CONNECTION_IHOMEMANAGER: "sungrow_ihomemanager",
                                  SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE: "sungrow_ihomemanager_native"}[connection_type]
                    self._battery_profile_data = {
                        **getattr(self, "_battery_profile_data", {}),
                        CONF_BATTERY_CONNECTION_PROFILE: profile_id,
                        CONF_SUNGROW_CONNECTION_TYPE: connection_type,
                    }
                    if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE:
                        self._ml_options[CONF_MONITORING_MODE] = True
                    if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER:
                        self._sungrow_data[CONF_MONITORING_MODE] = True
                    _LOGGER.info(
                        "Sungrow %s Modbus connection successful: host=%s, SOC=%.1f%%, SOH=%.1f%%",
                        connection_type,
                        host,
                        test_result.get("battery_soc", 0),
                        test_result.get("battery_soh", 0),
                    )
                    # Go directly to creating the entry (skip secondary)
                    return self._create_final_entry()
                else:
                    errors["base"] = (
                        "sungrow_inverter_cannot_connect"
                        if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE
                        else "cannot_connect"
                    )

        return self.async_show_form(
            step_id="sungrow",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SUNGROW_CONNECTION_TYPE,
                        default=getattr(self, "_battery_profile_data", {}).get(
                            CONF_SUNGROW_CONNECTION_TYPE,
                            SUNGROW_CONNECTION_DIRECT,
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=key, label=label)
                                for key, label in SUNGROW_CONNECTION_TYPES.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(CONF_SUNGROW_HOST): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Optional(CONF_SUNGROW_PORT, default=DEFAULT_SUNGROW_PORT): NumberSelector(
                        NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
                    ),
                    vol.Optional(
                        CONF_SUNGROW_SLAVE_ID, default=DEFAULT_SUNGROW_SLAVE_ID
                    ): NumberSelector(
                        NumberSelectorConfig(min=1, max=247, step=1, mode=NumberSelectorMode.BOX)
                    ),
                    **sungrow_native_schema({}),
                }
            ),
            errors=errors,
        )

    # ---- FoxESS Config Flow Steps ----

    async def async_step_foxess_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose FoxESS connection type: TCP, Serial, Cloud, or entity bridge."""
        if user_input is not None:
            conn_type = user_input.get(
                CONF_FOXESS_CONNECTION_TYPE,
                getattr(self, "_battery_profile_data", {}).get(
                    CONF_FOXESS_CONNECTION_TYPE,
                    FOXESS_CONNECTION_TCP,
                ),
            )
            if conn_type == FOXESS_CONNECTION_SERIAL:
                return await self.async_step_foxess_serial()
            if conn_type == FOXESS_CONNECTION_CLOUD:
                self._foxess_data = {
                    CONF_FOXESS_CONNECTION_TYPE: FOXESS_CONNECTION_CLOUD,
                }
                return await self.async_step_foxess_cloud()
            if conn_type == FOXESS_CONNECTION_ENTITY:
                self._foxess_data = {
                    CONF_FOXESS_CONNECTION_TYPE: FOXESS_CONNECTION_ENTITY,
                }
                return await self.async_step_foxess_entity()
            else:
                return await self.async_step_foxess_tcp()

        return self.async_show_form(
            step_id="foxess_connection",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_FOXESS_CONNECTION_TYPE,
                        default=getattr(self, "_battery_profile_data", {}).get(
                            CONF_FOXESS_CONNECTION_TYPE,
                            FOXESS_CONNECTION_TCP,
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=FOXESS_CONNECTION_TCP, label="Modbus TCP (LAN/Wi-Fi)"),
                                SelectOptionDict(value=FOXESS_CONNECTION_SERIAL, label="RS485 Serial"),
                                SelectOptionDict(value=FOXESS_CONNECTION_CLOUD, label="FoxESS Cloud API"),
                                SelectOptionDict(value=FOXESS_CONNECTION_ENTITY, label="Entity bridge (foxess_modbus)"),
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    async def async_step_foxess_entity(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure FoxESS via nathanmarlor/foxess_modbus entities."""
        errors: dict[str, str] = {}
        entries = _foxess_modbus_entry_options(self.hass)

        if user_input is not None:
            selected_entry_id = ""
            profile_entry_id = getattr(self, "_battery_profile_data", {}).get(
                CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID,
                "",
            )
            if profile_entry_id:
                selected_entry_id = profile_entry_id
            elif len(entries) == 1:
                selected_entry_id = entries[0]["value"]
            elif entries:
                selected_entry_id = user_input.get(CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID, "")
            entity_prefix = (user_input.get(CONF_FOXESS_ENTITY_PREFIX) or "").strip()

            valid, error = await _validate_foxess_entity_bridge(
                self.hass,
                selected_entry_id,
                entity_prefix,
            )
            if valid:
                self._foxess_data = {
                    CONF_FOXESS_CONNECTION_TYPE: FOXESS_CONNECTION_ENTITY,
                }
                if selected_entry_id:
                    self._foxess_data[CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID] = selected_entry_id
                if entity_prefix:
                    self._foxess_data[CONF_FOXESS_ENTITY_PREFIX] = entity_prefix
                return self._create_final_entry()
            errors["base"] = error or "foxess_entity_connect_failed"

        schema: dict[Any, Any] = {}
        if len(entries) > 1:
            schema[
                vol.Required(CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID)
            ] = SelectSelector(
                SelectSelectorConfig(options=entries, mode=SelectSelectorMode.DROPDOWN)
            )
        elif not entries:
            schema[
                vol.Optional(CONF_FOXESS_ENTITY_PREFIX, default="")
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        else:
            schema[
                vol.Optional(CONF_FOXESS_ENTITY_PREFIX, default="")
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

        if len(entries) > 1:
            schema[
                vol.Optional(CONF_FOXESS_ENTITY_PREFIX, default="")
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

        return self.async_show_form(
            step_id="foxess_entity",
            data_schema=vol.Schema(schema),
            errors=errors,
        )

    async def async_step_foxess_tcp(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure FoxESS Modbus TCP connection."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input.get(CONF_FOXESS_HOST, "").strip()
            port = user_input.get(CONF_FOXESS_PORT, DEFAULT_FOXESS_PORT)
            slave_id = user_input.get(CONF_FOXESS_SLAVE_ID, DEFAULT_FOXESS_SLAVE_ID)

            if not host:
                errors["base"] = "foxess_host_required"
            else:
                # Test Modbus connection and auto-detect model
                test_result = await test_foxess_connection(
                    self.hass,
                    host,
                    port,
                    slave_id,
                    connection_type="tcp",
                )

                if test_result["success"]:
                    detected_model = test_result.get("model_family", "unknown")
                    self._foxess_data = {
                        CONF_FOXESS_HOST: host,
                        CONF_FOXESS_PORT: port,
                        CONF_FOXESS_SLAVE_ID: slave_id,
                        CONF_FOXESS_CONNECTION_TYPE: FOXESS_CONNECTION_TCP,
                        CONF_FOXESS_MODEL_FAMILY: detected_model,
                    }
                    _LOGGER.info(
                        "FoxESS Modbus TCP connection successful: host=%s, model=%s, SOC=%.1f%%",
                        host,
                        detected_model,
                        test_result.get("battery_soc", 0),
                    )
                    # Let user confirm/override model if in H3-Pro register family
                    if detected_model in ("H3-Pro", "H3-Smart"):
                        return await self.async_step_foxess_model()
                    return await self.async_step_foxess_cloud()
                else:
                    errors["base"] = "foxess_tcp_failed"

        return self.async_show_form(
            step_id="foxess_tcp",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FOXESS_HOST): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Optional(CONF_FOXESS_PORT, default=DEFAULT_FOXESS_PORT): NumberSelector(
                        NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
                    ),
                    vol.Optional(
                        CONF_FOXESS_SLAVE_ID, default=DEFAULT_FOXESS_SLAVE_ID
                    ): NumberSelector(
                        NumberSelectorConfig(min=1, max=247, step=1, mode=NumberSelectorMode.BOX)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_foxess_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure FoxESS RS485 serial connection."""
        errors: dict[str, str] = {}

        if user_input is not None:
            serial_port = user_input.get(CONF_FOXESS_SERIAL_PORT, "").strip()
            baudrate = user_input.get(
                CONF_FOXESS_SERIAL_BAUDRATE, DEFAULT_FOXESS_SERIAL_BAUDRATE
            )
            slave_id = user_input.get(CONF_FOXESS_SLAVE_ID, DEFAULT_FOXESS_SLAVE_ID)

            if not serial_port:
                errors["base"] = "foxess_serial_required"
            else:
                # Test serial connection
                test_result = await test_foxess_connection(
                    self.hass,
                    "",
                    0,
                    slave_id,
                    connection_type="serial",
                    serial_port=serial_port,
                    baudrate=baudrate,
                )

                if test_result["success"]:
                    detected_model = test_result.get("model_family", "unknown")
                    self._foxess_data = {
                        CONF_FOXESS_SERIAL_PORT: serial_port,
                        CONF_FOXESS_SERIAL_BAUDRATE: baudrate,
                        CONF_FOXESS_SLAVE_ID: slave_id,
                        CONF_FOXESS_CONNECTION_TYPE: FOXESS_CONNECTION_SERIAL,
                        CONF_FOXESS_MODEL_FAMILY: detected_model,
                    }
                    _LOGGER.info(
                        "FoxESS RS485 connection successful: port=%s, model=%s, SOC=%.1f%%",
                        serial_port,
                        detected_model,
                        test_result.get("battery_soc", 0),
                    )
                    # Let user confirm/override model if in H3-Pro register family
                    if detected_model in ("H3-Pro", "H3-Smart"):
                        return await self.async_step_foxess_model()
                    return await self.async_step_foxess_cloud()
                else:
                    errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="foxess_serial",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FOXESS_SERIAL_PORT, default="/dev/ttyUSB0"): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Optional(
                        CONF_FOXESS_SERIAL_BAUDRATE,
                        default=DEFAULT_FOXESS_SERIAL_BAUDRATE,
                    ): NumberSelector(
                        NumberSelectorConfig(min=1200, max=115200, step=1, mode=NumberSelectorMode.BOX)
                    ),
                    vol.Optional(
                        CONF_FOXESS_SLAVE_ID, default=DEFAULT_FOXESS_SLAVE_ID
                    ): NumberSelector(
                        NumberSelectorConfig(min=1, max=247, step=1, mode=NumberSelectorMode.BOX)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_foxess_model(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm or override detected FoxESS model family.

        Shown when auto-detection finds H3-Pro-class registers, since H3-Pro
        and H3 Smart share the same register address space.
        """
        if user_input is not None:
            selected = user_input.get(CONF_FOXESS_MODEL_FAMILY, FOXESS_MODEL_H3_PRO)
            self._foxess_data[CONF_FOXESS_MODEL_FAMILY] = selected
            _LOGGER.info("FoxESS model confirmed by user: %s", selected)
            return await self.async_step_foxess_cloud()

        detected = self._foxess_data.get(CONF_FOXESS_MODEL_FAMILY, FOXESS_MODEL_H3_PRO)

        return self.async_show_form(
            step_id="foxess_model",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FOXESS_MODEL_FAMILY, default=detected): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in FOXESS_MODEL_FAMILIES.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    async def async_step_foxess_cloud(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """FoxESS Cloud API key for cloud control or tariff schedule sync."""
        errors = {}
        cloud_required = (
            self._foxess_data.get(CONF_FOXESS_CONNECTION_TYPE) == FOXESS_CONNECTION_CLOUD
        )

        if user_input is not None:
            # Cloud is optional for Modbus setups, required for cloud-only setups.
            api_key = user_input.get(CONF_FOXESS_CLOUD_API_KEY, "").strip()
            if api_key:
                device_sn = user_input.get(CONF_FOXESS_CLOUD_DEVICE_SN, "").strip()
                # Validate connection
                try:
                    from .foxess_api import FoxESSCloudClient, _extract_device_sn

                    client = FoxESSCloudClient(api_key=api_key, device_sn=device_sn)
                    try:
                        devices = await client.get_device_list()
                        self._foxess_cloud_devices = devices
                        if not device_sn and len(devices) == 1:
                            device_sn = _extract_device_sn(devices[0])
                        if device_sn and devices and not any(
                            _extract_device_sn(device) == device_sn
                            for device in devices
                        ):
                            errors["base"] = "foxess_cloud_auth_failed"
                            return self._show_foxess_cloud_form(
                                errors,
                                api_key=api_key,
                                cloud_required=cloud_required,
                            )
                        if cloud_required and not device_sn:
                            errors["base"] = "foxess_cloud_device_required"
                            return self._show_foxess_cloud_form(
                                errors,
                                api_key=api_key,
                                cloud_required=cloud_required,
                            )
                    finally:
                        await client.close()

                    self._foxess_data[CONF_FOXESS_CLOUD_API_KEY] = api_key
                    self._foxess_data[CONF_FOXESS_CLOUD_DEVICE_SN] = device_sn
                    return self._create_final_entry()
                except Exception as e:
                    _LOGGER.error("FoxESS Cloud connection error: %s", e)
                    errors["base"] = "foxess_cloud_connection_error"
            else:
                if cloud_required:
                    errors["base"] = "foxess_cloud_required"
                    return self._show_foxess_cloud_form(
                        errors,
                        cloud_required=cloud_required,
                    )
                # Blank API key — skip cloud setup
                return self._create_final_entry()

        return self._show_foxess_cloud_form(errors, cloud_required=cloud_required)

    def _show_foxess_cloud_form(
        self,
        errors: dict[str, str],
        *,
        api_key: str = "",
        cloud_required: bool = False,
    ) -> FlowResult:
        """Show FoxESS Cloud API setup with a selector when devices are known."""
        device_field = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        devices = getattr(self, "_foxess_cloud_devices", []) or []
        device_options = []
        if devices:
            try:
                from .foxess_api import _extract_device_sn

                for device in devices:
                    sn = _extract_device_sn(device)
                    if sn:
                        label = device.get("stationName") or device.get("deviceName") or sn
                        device_options.append(SelectOptionDict(value=sn, label=f"{label} ({sn})"))
            except Exception:
                device_options = []
        if device_options:
            device_field = SelectSelector(
                SelectSelectorConfig(options=device_options, mode=SelectSelectorMode.DROPDOWN)
            )

        api_key_marker = vol.Required if cloud_required else vol.Optional
        device_marker = vol.Required if cloud_required else vol.Optional
        schema = {
            api_key_marker(CONF_FOXESS_CLOUD_API_KEY, default=api_key): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
        }
        device_key = (
            device_marker(CONF_FOXESS_CLOUD_DEVICE_SN)
            if cloud_required and device_options
            else device_marker(CONF_FOXESS_CLOUD_DEVICE_SN, default="")
        )
        schema[device_key] = device_field

        return self.async_show_form(
            step_id="foxess_cloud",
            data_schema=vol.Schema(schema),
            errors=errors,
        )

    async def async_step_goodwe_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure GoodWe inverter connection."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input.get(CONF_GOODWE_HOST, "").strip()
            protocol = user_input.get(CONF_GOODWE_PROTOCOL, "udp")
            port = resolve_goodwe_port(protocol, user_input.get(CONF_GOODWE_PORT))
            ems_prefix = user_input.get(CONF_GOODWE_EMS_ENTITY_PREFIX, "").strip()
            ems_control_mode = resolve_goodwe_ems_control_mode_for_protocol(
                self.hass,
                user_input.get(CONF_GOODWE_EMS_CONTROL_MODE),
                ems_prefix,
                protocol,
            )

            if not host:
                errors["base"] = "goodwe_connect_failed"
            else:
                resolved_ems_prefix = (
                    resolve_goodwe_ems_entity_prefix(self.hass, ems_prefix)
                    if ems_control_mode == GOODWE_EMS_CONTROL_ENTITY
                    else ems_prefix
                )
                ems_error = validate_goodwe_ems_control_mode(
                    self.hass,
                    ems_control_mode,
                    resolved_ems_prefix,
                )
                if ems_error:
                    errors["base"] = ems_error
                else:
                    entity_telemetry_prefix = ""
                    if protocol == "tcp" or port == DEFAULT_GOODWE_PORT_TCP:
                        entity_telemetry_prefix = await resolve_goodwe_entity_telemetry_prefix(
                            self.hass,
                            resolved_ems_prefix or ems_prefix,
                        )
                    result = (
                        {"success": True, "has_battery": True}
                        if entity_telemetry_prefix
                        else await test_goodwe_connection(self.hass, host, port)
                    )

                    if result.get("success"):
                        if not result.get("has_battery"):
                            errors["base"] = "goodwe_no_battery"
                        else:
                            self._goodwe_data = {
                                CONF_GOODWE_HOST: host,
                                CONF_GOODWE_PORT: port,
                                CONF_GOODWE_PROTOCOL: protocol,
                                CONF_GOODWE_EMS_CONTROL_MODE: ems_control_mode,
                            }
                            if ems_control_mode == GOODWE_EMS_CONTROL_ENTITY:
                                self._goodwe_data[
                                    CONF_GOODWE_EMS_ENTITY_PREFIX
                                ] = resolved_ems_prefix
                            _LOGGER.info(
                                "GoodWe connection successful%s: %s (SN: %s, %sW)",
                                (
                                    f" via telemetry entities '{entity_telemetry_prefix}'"
                                    if entity_telemetry_prefix
                                    else ""
                                ),
                                result.get("model_name"),
                                result.get("serial_number"),
                                result.get("rated_power"),
                            )
                            return self._create_final_entry()
                    else:
                        errors["base"] = "goodwe_connect_failed"

        current_host = user_input.get(CONF_GOODWE_HOST, "") if user_input else ""
        current_protocol = user_input.get(CONF_GOODWE_PROTOCOL, "udp") if user_input else "udp"
        current_port = (
            resolve_goodwe_port(current_protocol, user_input.get(CONF_GOODWE_PORT))
            if user_input
            else DEFAULT_GOODWE_PORT_UDP
        )
        current_ems_prefix = (
            user_input.get(CONF_GOODWE_EMS_ENTITY_PREFIX, "").strip()
            if user_input
            else ""
        )
        current_ems_control_mode = resolve_goodwe_ems_control_mode(
            user_input.get(CONF_GOODWE_EMS_CONTROL_MODE) if user_input else None,
            current_ems_prefix,
        )

        return self.async_show_form(
            step_id="goodwe_connection",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_GOODWE_HOST, default=current_host): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                    vol.Required(CONF_GOODWE_PROTOCOL, default=current_protocol): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value="udp", label="UDP direct control (port 8899)"),
                                SelectOptionDict(value="tcp", label="TCP / LAN Kit-20 (port 502)"),
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Required(
                        CONF_GOODWE_PORT, default=current_port
                    ): NumberSelector(
                        NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
                    ),
                    vol.Required(
                        CONF_GOODWE_EMS_CONTROL_MODE,
                        default=current_ems_control_mode,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=goodwe_ems_control_options(),
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Optional(
                        CONF_GOODWE_EMS_ENTITY_PREFIX,
                        default=current_ems_prefix or "goodwe",
                        description={
                            "suggested_value": current_ems_prefix or "goodwe"
                        },
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                }
            ),
            errors=errors,
        )

    async def async_step_tesla_provider(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Let user choose between Tesla Fleet and Teslemetry."""
        # Check if Tesla Fleet integration is configured and loaded
        self._tesla_fleet_available = False
        self._tesla_fleet_token = None

        tesla_fleet_entries = self.hass.config_entries.async_entries("tesla_fleet")
        if tesla_fleet_entries:
            for tesla_entry in tesla_fleet_entries:
                if tesla_entry.state == ConfigEntryState.LOADED:
                    try:
                        if CONF_TOKEN in tesla_entry.data:
                            token_data = tesla_entry.data[CONF_TOKEN]
                            if CONF_ACCESS_TOKEN in token_data:
                                self._tesla_fleet_token = token_data[CONF_ACCESS_TOKEN]
                                self._tesla_fleet_available = True
                                _LOGGER.info(
                                    "Tesla Fleet integration detected and available"
                                )
                                break
                    except Exception as e:
                        _LOGGER.warning(
                            "Failed to extract tokens from Tesla Fleet integration: %s",
                            e,
                        )

        # Build the labelled EV provider choices once for reuse below
        ev_provider_choices = _build_tesla_ev_provider_choices(self.hass)

        def _build_schema(include_fleet: bool) -> vol.Schema:
            energy_options: list[SelectOptionDict] = [
                SelectOptionDict(
                    value=TESLA_PROVIDER_POWERSYNC,
                    label="PowerSync (Free - sign in with Tesla, recommended)",
                ),
            ]
            if include_fleet:
                energy_options.append(
                    SelectOptionDict(
                        value=TESLA_PROVIDER_FLEET_API,
                        label="Tesla Fleet API (Free - uses existing Tesla Fleet integration)",
                    )
                )
            energy_options.append(
                SelectOptionDict(
                    value=TESLA_PROVIDER_TESLEMETRY,
                    label="Teslemetry (~$4/month)",
                )
            )

            ev_options = [
                SelectOptionDict(value=k, label=v)
                for k, v in ev_provider_choices.items()
            ]

            return vol.Schema(
                {
                    vol.Required(
                        CONF_TESLA_API_PROVIDER, default=TESLA_PROVIDER_POWERSYNC
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=energy_options,
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Required(
                        CONF_TESLA_EV_API_PROVIDER,
                        default=TESLA_EV_API_PROVIDER_NONE,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=ev_options,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            )

        async def _handle_ev_provider_selection(
            user_input_local: dict[str, Any],
        ) -> FlowResult | None:
            """Stash and validate the EV provider choice. Returns a follow-up
            FlowResult when the user picked Teslemetry-without-detection (token
            entry), or None to indicate the caller should continue normally."""
            ev_choice = user_input_local.get(
                CONF_TESLA_EV_API_PROVIDER, TESLA_EV_API_PROVIDER_NONE
            )
            self._tesla_ev_provider = ev_choice
            detected = _detect_tesla_ev_integrations(self.hass)
            if (
                ev_choice == TESLA_EV_API_PROVIDER_FLEET_API
                and not detected["tesla_fleet"]
            ):
                # Hard fail — Tesla Fleet OAuth can't be entered manually here
                return self.async_show_form(
                    step_id="tesla_provider",
                    data_schema=_build_schema(self._tesla_fleet_available),
                    errors={CONF_TESLA_EV_API_PROVIDER: "tesla_fleet_not_installed"},
                )
            if (
                ev_choice == TESLA_EV_API_PROVIDER_TESLEMETRY
                and not detected["teslemetry"]
            ):
                # Will need a follow-up token entry step (handled after energy
                # provider validation succeeds, since both flows share that
                # step). Mark a flag so we know to route there.
                self._tesla_ev_needs_teslemetry_token = True
            else:
                self._tesla_ev_needs_teslemetry_token = False
            return None

        # If Tesla Fleet is not available, offer PowerSync (free) or Teslemetry (paid)
        if not self._tesla_fleet_available:
            if user_input is not None:
                ev_followup = await _handle_ev_provider_selection(user_input)
                if ev_followup is not None:
                    return ev_followup
                self._selected_provider = user_input[CONF_TESLA_API_PROVIDER]
                if self._selected_provider == TESLA_PROVIDER_POWERSYNC:
                    return await self.async_step_powersync()
                return await self.async_step_teslemetry()

            return self.async_show_form(
                step_id="tesla_provider",
                data_schema=_build_schema(include_fleet=False),
            )

        # Tesla Fleet is available - let user choose
        if user_input is not None:
            ev_followup = await _handle_ev_provider_selection(user_input)
            if ev_followup is not None:
                return ev_followup

            self._selected_provider = user_input[CONF_TESLA_API_PROVIDER]

            if self._selected_provider == TESLA_PROVIDER_POWERSYNC:
                _LOGGER.info("User selected PowerSync.cc cloud proxy")
                return await self.async_step_powersync()

            if self._selected_provider == TESLA_PROVIDER_FLEET_API:
                # User chose Fleet API - validate and get sites
                _LOGGER.info("User selected Tesla Fleet API")
                validation_result = await validate_fleet_api_token(
                    self.hass, self._tesla_fleet_token
                )

                if validation_result["success"]:
                    # Store empty Teslemetry token (we'll use Fleet API in __init__.py)
                    # AND persist the provider choice so that on HA restart the
                    # integration remembers we picked Fleet API instead of
                    # defaulting back to Teslemetry (which would then 401 on
                    # the empty token and break the Tesla coordinator).
                    # Also persist the regional base URL so EU/AP users don't hit
                    # the hardcoded NA endpoint on every subsequent API call.
                    self._teslemetry_data = {
                        CONF_TESLEMETRY_API_TOKEN: "",
                        CONF_TESLA_API_PROVIDER: TESLA_PROVIDER_FLEET_API,
                        CONF_FLEET_API_BASE_URL: validation_result.get("base_url", FLEET_API_BASE_URL),
                    }
                    self._tesla_sites = validation_result.get("sites", [])
                    return await self.async_step_site_selection()
                else:
                    # Fleet API validation failed - show error
                    errors = {"base": validation_result.get("error", "unknown")}
                    return self.async_show_form(
                        step_id="tesla_provider",
                        data_schema=_build_schema(include_fleet=True),
                        errors=errors,
                    )
            else:
                # User chose Teslemetry
                _LOGGER.info("User selected Teslemetry")
                return await self.async_step_teslemetry()

        # Show provider selection form — default to PowerSync (free, recommended)
        return self.async_show_form(
            step_id="tesla_provider",
            data_schema=_build_schema(include_fleet=True),
            description_placeholders={
                "fleet_detected": "✓ Tesla Fleet integration detected!",
            },
        )

    async def async_step_teslemetry(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle Teslemetry API token entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            teslemetry_token = user_input.get(CONF_TESLEMETRY_API_TOKEN, "").strip()

            if teslemetry_token:
                validation_result = await validate_teslemetry_token(
                    self.hass, teslemetry_token
                )

                if validation_result["success"]:
                    self._teslemetry_data = user_input
                    self._tesla_sites = validation_result.get("sites", [])
                    return await self.async_step_site_selection()
                else:
                    errors["base"] = validation_result.get("error", "unknown")
            else:
                errors["base"] = "no_token_provided"

        data_schema = vol.Schema(
            {
                vol.Required(CONF_TESLEMETRY_API_TOKEN): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )

        return self.async_show_form(
            step_id="teslemetry",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "teslemetry_url": "https://teslemetry.com",
            },
        )

    async def async_step_tesla_ev_teslemetry_token(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Collect a Teslemetry API token used exclusively for vehicle commands.

        Reached when the user picked Teslemetry as the EV provider but the
        Teslemetry HA integration is not installed. The token entered here is
        stored under CONF_TESLA_EV_TELEMETRY_TOKEN and used by
        get_tesla_vehicle_api_token() at runtime — kept separate from the
        energy-site Teslemetry token so users can mix providers freely.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            token = user_input.get(CONF_TESLA_EV_TELEMETRY_TOKEN, "").strip()
            if token:
                validation_result = await validate_teslemetry_token(self.hass, token)
                if validation_result["success"]:
                    self._tesla_ev_teslemetry_token = token
                    return self._create_final_entry()
                errors["base"] = validation_result.get("error", "unknown")
            else:
                errors["base"] = "no_token_provided"

        return self.async_show_form(
            step_id="tesla_ev_teslemetry_token",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_TESLA_EV_TELEMETRY_TOKEN): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "teslemetry_url": "https://teslemetry.com",
            },
        )

    async def async_step_powersync(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle PowerSync.cc cloud proxy token entry.

        Flow:
        1. Show a form with a button/link to https://api.powersync.cc/auth/start
        2. User signs in with Tesla in their browser, gets a `psync_xxx` token
        3. User pastes it back into HA, we validate it against the proxy
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            powersync_token = user_input.get(CONF_TESLEMETRY_API_TOKEN, "").strip()

            if powersync_token:
                validation_result = await validate_powersync_token(
                    self.hass, powersync_token
                )

                if validation_result["success"]:
                    # Reuse the teslemetry token slot — coordinator picks the right
                    # base URL based on CONF_TESLA_API_PROVIDER
                    self._teslemetry_data = {
                        CONF_TESLEMETRY_API_TOKEN: powersync_token,
                        CONF_TESLA_API_PROVIDER: TESLA_PROVIDER_POWERSYNC,
                        CONF_POWERSYNC_CLIENT_INSTANCE_ID: (
                            self._powersync_client_instance_id
                        ),
                    }
                    self._tesla_sites = validation_result.get("sites", [])
                    return await self.async_step_site_selection()
                errors["base"] = validation_result.get("error", "unknown")
            else:
                errors["base"] = "no_token_provided"

        data_schema = vol.Schema(
            {
                vol.Required(CONF_TESLEMETRY_API_TOKEN): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )

        return self.async_show_form(
            step_id="powersync",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "auth_url": powersync_auth_start_url(
                    self._powersync_client_instance_id
                ),
            },
        )

    def _globird_plan_schema(self, current: dict[str, Any] | None = None) -> vol.Schema:
        """Build the GloBird plan selector schema."""
        return _build_globird_plan_schema(
            current,
            rate_unit=self._selector_unit(),
            currency_unit=self._currency(),
        )

    async def async_step_globird_plan(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select the exact GloBird plan before AEMO spike setup."""
        if user_input is not None:
            plan = user_input.get(CONF_GLOBIRD_PLAN, GLOBIRD_PLAN_NOT_ZEROHERO)
            self._globird_data = {CONF_GLOBIRD_PLAN: plan}
            if plan == GLOBIRD_PLAN_ZEROHERO_CUSTOM:
                for key in (
                    CONF_GLOBIRD_ZEROHERO_START,
                    CONF_GLOBIRD_ZEROHERO_END,
                    CONF_GLOBIRD_ZEROHERO_EXPORT_CAP_KWH,
                    CONF_GLOBIRD_ZEROHERO_SUPER_EXPORT_RATE,
                    CONF_GLOBIRD_ZEROHERO_CREDIT_AMOUNT,
                    CONF_GLOBIRD_ZEROHERO_IMPORT_LIMIT_KW,
                    CONF_GLOBIRD_ZEROCHARGE_START,
                    CONF_GLOBIRD_ZEROCHARGE_END,
                    CONF_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH,
                ):
                    self._globird_data[key] = user_input.get(key)
            return await self.async_step_globird_portal()

        return self.async_show_form(
            step_id="globird_plan",
            data_schema=self._globird_plan_schema(),
        )

    async def async_step_globird_portal(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Offer GloBird portal connection during initial setup."""
        if user_input is not None:
            if user_input.get("connect_globird_portal", True):
                return await self.async_step_globird_portal_login()
            return await self.async_step_aemo_config()

        return self.async_show_form(
            step_id="globird_portal",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "connect_globird_portal", default=True
                    ): BooleanSelector(),
                }
            ),
        )

    async def async_step_globird_portal_login(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Authenticate with the GloBird portal during initial setup."""
        errors: dict[str, str] = {}

        if user_input is not None:
            email = user_input.get(CONF_GLOBIRD_EMAIL, "")
            password = user_input.get(CONF_GLOBIRD_PASSWORD, "")
            if email and password:
                error = await _validate_globird_credentials(email, password)
                if error is None:
                    self._globird_data[CONF_GLOBIRD_EMAIL] = email
                    self._globird_data[CONF_GLOBIRD_PASSWORD] = password
                    return await self.async_step_aemo_config()
                errors["base"] = error
            else:
                errors["base"] = "invalid_globird_auth"

        return self.async_show_form(
            step_id="globird_portal_login",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_GLOBIRD_EMAIL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.EMAIL)
                    ),
                    vol.Required(CONF_GLOBIRD_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_aemo_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle AEMO spike detection configuration."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Validate AEMO region is selected if enabled
            aemo_enabled = user_input.get(CONF_AEMO_SPIKE_ENABLED, False)

            if aemo_enabled:
                region = user_input.get(CONF_AEMO_REGION)
                if not region:
                    errors["base"] = "aemo_region_required"
                else:
                    # Store AEMO config
                    self._aemo_data = {
                        CONF_AEMO_SPIKE_ENABLED: True,
                        CONF_AEMO_REGION: region,
                        CONF_AEMO_SPIKE_THRESHOLD: user_input.get(
                            CONF_AEMO_SPIKE_THRESHOLD, 3000.0
                        ),
                    }

                    return await self._route_after_globird_aemo_setup()
            else:
                # AEMO disabled
                self._aemo_data = {CONF_AEMO_SPIKE_ENABLED: False}

                return await self._route_after_globird_aemo_setup()

        # Build region choices
        region_options = [
            SelectOptionDict(value=k, label=v)
            for k, v in AEMO_REGIONS.items()
        ]

        # Default to enabled if in AEMO-only mode
        default_enabled = self._aemo_only_mode

        data_schema = vol.Schema(
            {
                vol.Optional(CONF_AEMO_SPIKE_ENABLED, default=default_enabled): BooleanSelector(),
                vol.Optional(CONF_AEMO_REGION): SelectSelector(
                    SelectSelectorConfig(
                        options=region_options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_AEMO_SPIKE_THRESHOLD, default=3000.0): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=20000,
                        step=100,
                        unit_of_measurement=self._selector_unit("market_rate"),
                        mode=NumberSelectorMode.BOX,
                    )
                ),
            }
        )

        threshold_hint = (
            "Default: $3,000/MWh. GloBird spike exports use $3,000/MWh. "
            "Adjust only if your plan specifies a different threshold."
        )
        if self._selected_electricity_provider in ("globird", "aemo_vpp"):
            threshold_hint += (
                "\n\nTesla Powerwall users only: set the correct Globird/TOU tariff in "
                "the Tesla app before continuing. After changing the Tesla tariff, "
                "restart Home Assistant or reload PowerSync so the tariff scheduler "
                "fetches and caches the new baseline. Other battery systems, including "
                "Sigenergy and FoxESS cloud, configure the Globird/TOU custom tariff in "
                "PowerSync after selecting the battery system."
            )

        return self.async_show_form(
            step_id="aemo_config",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={
                "threshold_hint": threshold_hint,
            },
        )

    async def _route_after_globird_aemo_setup(self) -> FlowResult:
        """Collect an account-specific FOUR4FREE tariff when requested."""
        if (
            getattr(self, "_globird_data", {}).get(CONF_GLOBIRD_PLAN)
            == GLOBIRD_PLAN_FOUR4FREE_CUSTOM
        ):
            return await self.async_step_custom_tariff()
        return await self.async_step_battery_system()

    async def async_step_agl(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure the AGL Battery Rewards export tariff."""
        if user_input is not None:
            peak_rate = float(
                user_input.get(
                    CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                    DEFAULT_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                )
            )
            offpeak_rate = float(
                user_input.get(
                    CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                    DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                )
            )
            daily_supply_charge = float(
                user_input.get(CONF_DAILY_SUPPLY_CHARGE, 0.0)
            )
            monthly_supply_charge = float(
                user_input.get(CONF_MONTHLY_SUPPLY_CHARGE, 0.0)
            )
            self._agl_data = {
                CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE: peak_rate,
                CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE: offpeak_rate,
                CONF_DAILY_SUPPLY_CHARGE: daily_supply_charge,
                CONF_MONTHLY_SUPPLY_CHARGE: monthly_supply_charge,
                CONF_AGL_IMPORT_SCHEDULE: user_input.get(
                    CONF_AGL_IMPORT_SCHEDULE, AGL_IMPORT_SCHEDULE_MANUAL
                ),
            }
            self._agl_peak_export_rate = peak_rate
            self._agl_offpeak_export_rate = offpeak_rate
            self._agl_import_schedule = user_input.get(
                CONF_AGL_IMPORT_SCHEDULE, AGL_IMPORT_SCHEDULE_MANUAL
            )
            if self._agl_import_schedule == AGL_IMPORT_SCHEDULE_AUSGRID_SEASONAL:
                from .agl import build_ausgrid_seasonal_import_periods

                self._tariff_seasons, periods = build_ausgrid_seasonal_import_periods(
                    summer_offpeak_rate=float(user_input[CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE]) / 100,
                    summer_peak_rate=float(user_input[CONF_AGL_SUMMER_PEAK_IMPORT_RATE]) / 100,
                    winter_offpeak_rate=float(user_input[CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE]) / 100,
                    winter_peak_rate=float(user_input[CONF_AGL_WINTER_PEAK_IMPORT_RATE]) / 100,
                )
                self._tariff_plan_name = "AGL / Ausgrid Seasonal TOU"
                self._tariff_offpeak_rate = float(user_input[CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE]) / 100
                self._tariff_fit_rate = offpeak_rate / 100
                self._custom_tariff_data = self._build_tariff_from_periods(periods)
                self._agl_data.update({
                    CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE: user_input[CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE],
                    CONF_AGL_SUMMER_PEAK_IMPORT_RATE: user_input[CONF_AGL_SUMMER_PEAK_IMPORT_RATE],
                    CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE: user_input[CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE],
                    CONF_AGL_WINTER_PEAK_IMPORT_RATE: user_input[CONF_AGL_WINTER_PEAK_IMPORT_RATE],
                })
                return await self.async_step_battery_system()
            return await self.async_step_custom_tariff()

        return self.async_show_form(
            step_id="agl",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_AGL_IMPORT_SCHEDULE,
                        default=AGL_IMPORT_SCHEDULE_MANUAL,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[SelectOptionDict(value=key, label=label) for key, label in AGL_IMPORT_SCHEDULES.items()],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE, default=20.0): NumberSelector(NumberSelectorConfig(min=0, max=200, step=0.01, unit_of_measurement=self._selector_unit(), mode=NumberSelectorMode.BOX)),
                    vol.Optional(CONF_AGL_SUMMER_PEAK_IMPORT_RATE, default=35.0): NumberSelector(NumberSelectorConfig(min=0, max=200, step=0.01, unit_of_measurement=self._selector_unit(), mode=NumberSelectorMode.BOX)),
                    vol.Optional(CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE, default=20.0): NumberSelector(NumberSelectorConfig(min=0, max=200, step=0.01, unit_of_measurement=self._selector_unit(), mode=NumberSelectorMode.BOX)),
                    vol.Optional(CONF_AGL_WINTER_PEAK_IMPORT_RATE, default=35.0): NumberSelector(NumberSelectorConfig(min=0, max=200, step=0.01, unit_of_measurement=self._selector_unit(), mode=NumberSelectorMode.BOX)),
                    vol.Required(
                        CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                        default=DEFAULT_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=200,
                            step=0.01,
                            unit_of_measurement=self._selector_unit(),
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                        default=DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=200,
                            step=0.01,
                            unit_of_measurement=self._selector_unit(),
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_DAILY_SUPPLY_CHARGE,
                        default=0.0,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.0,
                            max=500.0,
                            step=0.01,
                            unit_of_measurement=self._selector_unit("daily"),
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_MONTHLY_SUPPLY_CHARGE,
                        default=0.0,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.0,
                            max=500.0,
                            step=0.01,
                            unit_of_measurement=self._selector_unit("monthly"),
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
        )

    async def async_step_custom_tariff(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure a custom tariff during initial setup."""
        errors: dict[str, str] = {}
        is_agl = self._selected_electricity_provider == "agl"
        is_four4free_custom = (
            getattr(self, "_globird_data", {}).get(CONF_GLOBIRD_PLAN)
            == GLOBIRD_PLAN_FOUR4FREE_CUSTOM
        )
        rate_step = 0.01 if is_agl else 0.1

        if user_input is not None:
            if (
                user_input.get("skip_tariff", False)
                and not is_agl
                and not is_four4free_custom
            ):
                self._custom_tariff_data = {}
                return await self.async_step_battery_system()

            tariff_type = user_input.get("tariff_type", "tou")
            self._tariff_plan_name = user_input.get("plan_name", "")
            self._tariff_offpeak_rate = user_input.get("offpeak_rate", 15) / 100
            self._tariff_fit_rate = (
                getattr(
                    self,
                    "_agl_offpeak_export_rate",
                    DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                )
                / 100
                if is_agl
                else user_input.get("fit_rate", 5) / 100
            )

            if tariff_type == "flat":
                flat_rate = user_input.get("flat_rate", 30) / 100
                self._tariff_seasons = [
                    {"name": "All Year", "from_month": 1, "to_month": 12}
                ]
                self._custom_tariff_data = self._build_tariff_from_periods(
                    [
                        {
                            "name": "ALL",
                            "start": 0,
                            "end": 24,
                            "days": "all_days",
                            "import_rate": flat_rate,
                            "export_rate": self._tariff_fit_rate,
                        }
                    ],
                )
                return await self.async_step_battery_system()

            self._tariff_periods = []
            self._tariff_seasons = (
                []
                if user_input.get("seasonal_rates", False)
                else [
                    {
                        "name": "All Year",
                        "from_month": 1,
                        "to_month": 12,
                    }
                ]
            )
            if user_input.get("seasonal_rates", False):
                return await self.async_step_tariff_season()
            return await self.async_step_tariff_period()

        tariff_type_options = {
            "flat": "Flat Rate (single rate all day)",
            "tou": "Time of Use (multiple periods)",
        }

        schema_fields: dict[Any, Any] = {
            vol.Optional(
                "plan_name",
                default=(
                    "AGL Battery Rewards"
                    if is_agl
                    else "FOUR4FREE"
                    if is_four4free_custom
                    else ""
                ),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Required("tariff_type", default="tou"): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in tariff_type_options.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional("flat_rate", default=30): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=200,
                    step=rate_step,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required("offpeak_rate", default=15): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=200,
                    step=rate_step,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional("seasonal_rates", default=False): BooleanSelector(),
        }
        if not is_agl and not is_four4free_custom:
            schema_fields[
                vol.Optional("skip_tariff", default=False)
            ] = BooleanSelector()
        if not is_agl:
            schema_fields[
                vol.Required("fit_rate", default=5)
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=-100,
                    max=100,
                    step=0.1,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            )

        return self.async_show_form(
            step_id="custom_tariff",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={
                "info": (
                    f"Configure your electricity tariff. All rates in "
                    f"{self._selector_unit()}. For TOU, you'll add time periods "
                    "in the next step."
                    + (
                        " AGL's 17:00-21:00 and off-peak export rates are "
                        "applied automatically."
                        if is_agl
                        else ""
                    )
                ),
                "skip_hint": (
                    "Enter the import rates from your current AGL Energy Price "
                    "Fact Sheet."
                    if is_agl
                    else "You can skip this and configure rates later."
                ),
            },
        )

    @staticmethod
    def _months_in_tariff_season(from_month: int, to_month: int) -> list[int]:
        """Expand an inclusive, possibly year-wrapping month range."""
        if not 1 <= from_month <= 12 or not 1 <= to_month <= 12:
            return []
        if from_month <= to_month:
            return list(range(from_month, to_month + 1))
        return list(range(from_month, 13)) + list(range(1, to_month + 1))

    @classmethod
    def _tariff_seasons_error(cls, seasons: list[dict]) -> str | None:
        """Validate unique names and exact, non-overlapping year coverage."""
        if not seasons:
            return "season_required"

        names: set[str] = set()
        coverage: dict[int, str] = {}
        has_all_year_fallback = False
        for season in seasons:
            name = str(season.get("name", "")).strip()
            if not name or name.casefold() in names:
                return "season_name_invalid"
            names.add(name.casefold())
            try:
                from_month = int(season.get("from_month"))
                to_month = int(season.get("to_month"))
            except (TypeError, ValueError):
                return "season_month_invalid"
            months = cls._months_in_tariff_season(from_month, to_month)
            if not months:
                return "season_month_invalid"
            if name.casefold() == "all year":
                if months != list(range(1, 13)):
                    return "season_month_invalid"
                has_all_year_fallback = True
                continue
            for month in months:
                if month in coverage:
                    return "season_month_overlap"
                coverage[month] = name

        if not has_all_year_fallback and set(coverage) != set(range(1, 13)):
            return "season_month_gap"
        return None

    @staticmethod
    def _tariff_season_options(seasons: list[dict]) -> list[SelectOptionDict]:
        """Build selector options for existing tariff seasons."""
        return [
            SelectOptionDict(value=str(season["name"]), label=str(season["name"]))
            for season in seasons
        ]

    @staticmethod
    def _tariff_month_options() -> list[SelectOptionDict]:
        """Build month selector options without relying on locale state."""
        names = (
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        )
        return [
            SelectOptionDict(value=str(index), label=name)
            for index, name in enumerate(names, 1)
        ]

    async def async_step_tariff_season(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Define calendar seasons before adding their TOU periods."""
        errors: dict[str, str] = {}
        seasons = getattr(self, "_tariff_seasons", [])

        if user_input is not None:
            remove_season = user_input.get("remove_season", "none")
            if remove_season != "none":
                self._tariff_seasons = [
                    season
                    for season in seasons
                    if season.get("name") != remove_season
                ]
                return await self.async_step_tariff_season()

            if not user_input.get("finish_seasons", False):
                name = str(user_input.get("season_name", "")).strip()
                try:
                    from_month = int(user_input.get("from_month", 11))
                    to_month = int(user_input.get("to_month", 3))
                except (TypeError, ValueError):
                    from_month = to_month = 0
                candidate = {
                    "name": name,
                    "from_month": from_month,
                    "to_month": to_month,
                }
                existing_names = {
                    str(season.get("name", "")).casefold() for season in seasons
                }
                if not name or name.casefold() in existing_names:
                    errors["base"] = "season_name_invalid"
                elif not self._months_in_tariff_season(from_month, to_month):
                    errors["base"] = "season_month_invalid"
                else:
                    seasons.append(candidate)

            if not errors:
                if user_input.get("add_another", False):
                    return await self.async_step_tariff_season()
                error = self._tariff_seasons_error(seasons)
                if error:
                    errors["base"] = error
                else:
                    return await self.async_step_tariff_period()

        count = len(seasons)
        default_name = "High Season" if count == 0 else "Low Season"
        default_from = "11" if count == 0 else "4"
        default_to = "3" if count == 0 else "10"
        schema_fields: dict[Any, Any] = {
            vol.Optional("season_name", default=default_name): TextSelector(
                TextSelectorConfig(type=TextSelectorType.TEXT)
            ),
            vol.Optional("from_month", default=default_from): SelectSelector(
                SelectSelectorConfig(
                    options=self._tariff_month_options(),
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional("to_month", default=default_to): SelectSelector(
                SelectSelectorConfig(
                    options=self._tariff_month_options(),
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional("add_another", default=False): BooleanSelector(),
            vol.Optional("finish_seasons", default=False): BooleanSelector(),
        }
        if count:
            schema_fields = {
                vol.Optional("remove_season", default="none"): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value="none", label="Keep all seasons"),
                            *self._tariff_season_options(seasons),
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                **schema_fields,
            }

        summary = ", ".join(
            f"{season['name']} ({season['from_month']}-{season['to_month']})"
            for season in seasons
        )
        return self.async_show_form(
            step_id="tariff_season",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={"season_info": summary or "No seasons added yet."},
        )

    @staticmethod
    def _pop_tariff_period(
        periods: list[dict], selection: object
    ) -> dict | None:
        """Remove one explicitly selected tariff period, failing closed."""
        try:
            index = int(str(selection))
        except (TypeError, ValueError):
            return None
        if index < 0 or index >= len(periods):
            return None
        return periods.pop(index)

    @staticmethod
    def _tariff_period_remove_options(
        periods: list[dict],
    ) -> list[SelectOptionDict]:
        """Build unambiguous selector options for removing a tariff period."""
        day_labels = {
            "weekdays": "Mon-Fri",
            "weekends": "Sat-Sun",
            "all_days": "Mon-Sun",
        }
        options = [
            SelectOptionDict(value="none", label="Keep all added periods")
        ]
        for index, period in enumerate(periods):
            label = {
                "PEAK": "Peak",
                "SHOULDER": "Shoulder",
                "OFF_PEAK": "Off-Peak",
                "SUPER_OFF_PEAK": "Super Off-Peak",
            }.get(period.get("name"), str(period.get("name", "Period")))
            options.append(
                SelectOptionDict(
                    value=str(index),
                    label=(
                        f"Remove {index + 1}. {label} "
                        f"{int(period.get('start', 0)):02d}:00-"
                        f"{int(period.get('end', 24)):02d}:00 "
                        f"{day_labels.get(period.get('days'), 'Mon-Sun')}"
                    ),
                )
            )
        return options

    async def async_step_tariff_period(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add a custom tariff period during initial setup."""
        errors: dict[str, str] = {}
        is_agl = self._selected_electricity_provider == "agl"
        rate_step = 0.01 if is_agl else 0.1

        if user_input is not None:
            remove_period = user_input.get("remove_period", "none")
            if remove_period != "none":
                self._pop_tariff_period(self._tariff_periods, remove_period)
                return await self.async_step_tariff_period()

            try:
                start_hour = int(user_input.get("period_start", "15:00").split(":")[0])
                end_hour = int(user_input.get("period_end", "21:00").split(":")[0])
            except (ValueError, IndexError):
                start_hour = 15
                end_hour = 21

            self._tariff_periods.append(
                {
                    "name": user_input.get("period_type", "PEAK"),
                    "season": user_input.get(
                        "season",
                        getattr(self, "_tariff_seasons", [{"name": "All Year"}])[0][
                            "name"
                        ],
                    ),
                    "start": start_hour,
                    "end": end_hour,
                    "days": user_input.get("period_days", "weekdays"),
                    "import_rate": user_input.get("import_rate", 45) / 100,
                    "export_rate": (
                        getattr(
                            self,
                            "_agl_offpeak_export_rate",
                            DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                        )
                        / 100
                        if is_agl
                        else user_input.get("export_rate", 5) / 100
                    ),
                }
            )

            if user_input.get("add_another", False):
                return await self.async_step_tariff_period()

            self._custom_tariff_data = self._build_tariff_from_periods(
                self._tariff_periods,
            )
            return await self.async_step_battery_system()

        tariff_hour_options = [
            SelectOptionDict(value=f"{h:02d}:00", label=f"{h:02d}:00")
            for h in range(24)
        ]
        day_options = {
            "weekdays": "Weekdays only (Mon-Fri)",
            "weekends": "Weekends only (Sat-Sun)",
            "all_days": "All days (Mon-Sun)",
        }
        period_types = {
            "PEAK": "Peak",
            "SHOULDER": "Shoulder",
            "OFF_PEAK": "Off-Peak",
            "SUPER_OFF_PEAK": "Super Off-Peak",
        }

        count = len(getattr(self, "_tariff_periods", []))
        added_desc = ""
        if count > 0:
            lines = []
            minor_unit = self._selector_unit()
            rate_precision = 2
            day_labels = {
                "weekdays": "Mon-Fri",
                "weekends": "Sat-Sun",
                "all_days": "Mon-Sun",
            }
            for idx, period in enumerate(self._tariff_periods, 1):
                season_prefix = (
                    f"{period.get('season')}: "
                    if len(getattr(self, "_tariff_seasons", [])) > 1
                    else ""
                )
                line = (
                    f"{idx}. {season_prefix}{period['name']} "
                    f"{period['start']:02d}:00-"
                    f"{period['end']:02d}:00 "
                    f"{day_labels.get(period.get('days'), 'Mon-Sun')}, import "
                    f"{period['import_rate'] * 100:.{rate_precision}f}{minor_unit}"
                )
                if not is_agl:
                    line += (
                        f", export {period['export_rate'] * 100:.2f}{minor_unit}"
                    )
                lines.append(line)
            added_desc = "Added periods:\n" + "\n".join(lines) + "\n\n"

        schema_fields: dict[Any, Any] = {
            vol.Required("period_type", default="PEAK"): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in period_types.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("period_start", default="15:00"): SelectSelector(
                SelectSelectorConfig(
                    options=tariff_hour_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("period_end", default="21:00"): SelectSelector(
                SelectSelectorConfig(
                    options=tariff_hour_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("period_days", default="weekdays"): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in day_options.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("import_rate", default=45): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=200,
                    step=rate_step,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional("add_another", default=False): BooleanSelector(),
        }
        seasons = getattr(
            self,
            "_tariff_seasons",
            [{"name": "All Year", "from_month": 1, "to_month": 12}],
        )
        if len(seasons) > 1 or seasons[0].get("name") != "All Year":
            schema_fields = {
                vol.Required("season", default=str(seasons[0]["name"])): SelectSelector(
                    SelectSelectorConfig(
                        options=self._tariff_season_options(seasons),
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                **schema_fields,
            }
        if count > 0:
            remove_field = vol.Optional("remove_period", default="none")
            schema_fields = {
                remove_field: SelectSelector(
                    SelectSelectorConfig(
                        options=self._tariff_period_remove_options(
                            self._tariff_periods
                        ),
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                **schema_fields,
            }
        if not is_agl:
            schema_fields[
                vol.Required("export_rate", default=5)
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=-100,
                    max=200,
                    step=0.1,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            )

        return self.async_show_form(
            step_id="tariff_period",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={
                "period_info": added_desc
                if added_desc
                else "Add your first tariff period. Remaining hours will be off-peak.",
            },
        )

    def _build_tariff_from_periods(self, periods: list[dict]) -> dict:
        """Build a Tesla-format tariff from a list of user-defined time periods.

        Each period with different rates gets a unique internal name (e.g. PEAK_1,
        PEAK_2) so the optimizer sees distinct prices for each time block.
        Remaining hours not covered by any period become OFF_PEAK. When calendar
        seasons are configured, each season is built independently.
        """
        def _day_ranges(scope: str) -> list[tuple[int, int]]:
            if scope == "weekdays":
                return [(1, 5)]
            if scope == "weekends":
                return [(0, 0), (6, 6)]
            return [(0, 6)]

        def _build_season(
            season_periods: list[dict],
        ) -> tuple[dict[str, list], dict[str, float], dict[str, float]]:
            tou_periods: dict[str, list] = {}
            energy_charges: dict[str, float] = {}
            sell_charges: dict[str, float] = {}

            # Assign unique names when the same period type has different rates.
            name_counters: dict[str, int] = {}
            for period in season_periods:
                base_name = period["name"]
                existing_key = None
                for key in tou_periods:
                    if key == base_name or key.startswith(base_name + "_"):
                        if (
                            energy_charges.get(key) == period["import_rate"]
                            and sell_charges.get(key) == period["export_rate"]
                        ):
                            existing_key = key
                            break

                if existing_key:
                    unique_name = existing_key
                elif base_name not in name_counters:
                    if base_name in tou_periods:
                        old_periods = tou_periods.pop(base_name)
                        old_import = energy_charges.pop(base_name)
                        old_export = sell_charges.pop(base_name)
                        new_name = f"{base_name}_1"
                        tou_periods[new_name] = old_periods
                        energy_charges[new_name] = old_import
                        sell_charges[new_name] = old_export
                        name_counters[base_name] = 2
                        unique_name = f"{base_name}_2"
                    else:
                        unique_name = base_name
                        name_counters[base_name] = 1
                else:
                    name_counters[base_name] += 1
                    unique_name = f"{base_name}_{name_counters[base_name]}"

                if unique_name not in tou_periods:
                    tou_periods[unique_name] = []
                for from_day, to_day in _day_ranges(
                    period.get("days", "weekdays")
                ):
                    tou_periods[unique_name].append(
                        {
                            "fromDayOfWeek": from_day,
                            "toDayOfWeek": to_day,
                            "fromHour": period["start"],
                            "toHour": period["end"],
                        }
                    )
                energy_charges[unique_name] = period["import_rate"]
                sell_charges[unique_name] = period["export_rate"]

            defined_hours_by_day = {day: set() for day in range(7)}

            def _days_between(start: int, end: int) -> list[int]:
                start %= 7
                end %= 7
                if start <= end:
                    return list(range(start, end + 1))
                return list(range(start, 7)) + list(range(0, end + 1))

            def _mark_hours(day: int, start: int, end: int) -> None:
                defined_hours_by_day[day % 7].update(range(start, end))

            for period_list in tou_periods.values():
                for item in period_list:
                    start_hour = int(item["fromHour"])
                    end_hour = int(item["toHour"])
                    for day in _days_between(
                        item["fromDayOfWeek"], item["toDayOfWeek"]
                    ):
                        if start_hour == end_hour:
                            _mark_hours(day, 0, 24)
                        elif start_hour < end_hour:
                            _mark_hours(day, start_hour, end_hour)
                        else:
                            _mark_hours(day, start_hour, 24)
                            _mark_hours(day + 1, 0, end_hour)

            offpeak_periods = []
            offpeak_gaps: dict[tuple[int, int], list[int]] = {}
            for day, defined_hours in defined_hours_by_day.items():
                gap_start = None
                for hour in range(25):
                    if hour < 24 and hour not in defined_hours:
                        if gap_start is None:
                            gap_start = hour
                    elif gap_start is not None:
                        offpeak_gaps.setdefault((gap_start, hour), []).append(day)
                        gap_start = None

            for (from_hour, to_hour), days in offpeak_gaps.items():
                sorted_days = sorted(days)
                range_start = sorted_days[0]
                previous_day = range_start
                for day in sorted_days[1:] + [None]:
                    if day is not None and day == previous_day + 1:
                        previous_day = day
                        continue
                    offpeak_periods.append(
                        {
                            "fromDayOfWeek": range_start,
                            "toDayOfWeek": previous_day,
                            "fromHour": from_hour,
                            "toHour": to_hour,
                        }
                    )
                    if day is not None:
                        range_start = previous_day = day

            if not offpeak_periods and not tou_periods:
                offpeak_periods.append(
                    {
                        "fromDayOfWeek": 0,
                        "toDayOfWeek": 6,
                        "fromHour": 0,
                        "toHour": 24,
                    }
                )

            if offpeak_periods:
                op_name = "OFF_PEAK_AUTO" if "OFF_PEAK" in tou_periods else "OFF_PEAK"
                tou_periods[op_name] = offpeak_periods
                energy_charges[op_name] = getattr(
                    self, "_tariff_offpeak_rate", 0.15
                )
                sell_charges[op_name] = getattr(self, "_tariff_fit_rate", 0.05)

            return tou_periods, energy_charges, sell_charges

        provider_name = {
            "agl": "AGL",
            "globird": "Globird Energy",
            "aemo_vpp": "VPP Provider",
            "nz": "NZ Provider",
            "other": "Custom Provider",
        }.get(getattr(self, "_selected_electricity_provider", "other"), "Custom")

        plan_name = getattr(self, "_tariff_plan_name", "") or f"{provider_name} TOU"
        tariff_currency = normalize_currency(
            getattr(self, "_tariff_currency", None),
            currency_for_provider(
                getattr(self, "_selected_electricity_provider", "other"),
                getattr(self, "hass", None),
            ),
        )

        season_defs = getattr(
            self,
            "_tariff_seasons",
            [{"name": "All Year", "from_month": 1, "to_month": 12}],
        )
        seasons: dict[str, dict] = {}
        energy_charges: dict[str, dict[str, float]] = {}
        sell_energy_charges: dict[str, dict[str, float]] = {}
        for season in season_defs:
            season_name = str(season["name"])
            matching_periods = [
                period
                for period in periods
                if period.get("season", season_name) == season_name
            ]
            tou_periods, buy_rates, sell_rates = _build_season(matching_periods)
            seasons[season_name] = {
                "fromMonth": int(season["from_month"]),
                "toMonth": int(season["to_month"]),
                "tou_periods": tou_periods,
            }
            energy_charges[season_name] = buy_rates
            sell_energy_charges[season_name] = sell_rates

        tariff = {
            "name": plan_name,
            "utility": provider_name,
            "currency": tariff_currency,
            "seasons": seasons,
            "energy_charges": energy_charges,
            "sell_tariff": {
                "energy_charges": sell_energy_charges,
            },
            # ``tou_periods`` deliberately groups ranges with the same rate
            # and expands a weekend into separate Sunday/Saturday entries. It
            # is therefore not a lossless representation of the options form.
            # Keep the user-authored rows alongside the runtime tariff so an
            # options reopen cannot replace them with generated off-peak gaps.
            "power_sync_explicit_periods": [dict(period) for period in periods],
        }
        if getattr(self, "_selected_electricity_provider", "other") == "agl":
            from .agl import apply_battery_rewards_export_rates

            peak_rate = (
                float(
                    getattr(
                        self,
                        "_agl_peak_export_rate",
                        DEFAULT_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                    )
                )
                / 100
            )
            offpeak_rate = (
                float(
                    getattr(
                        self,
                        "_agl_offpeak_export_rate",
                        DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                    )
                )
                / 100
            )
            tariff = apply_battery_rewards_export_rates(
                tariff,
                peak_export_rate=peak_rate,
                offpeak_export_rate=offpeak_rate,
            )
        return tariff

    async def async_step_nz_retailer(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle NZ retailer selection."""
        if user_input is not None:
            retailer = user_input.get(CONF_NZ_RETAILER, "nz_custom")
            zone = user_input.get(CONF_NZ_DISTRIBUTION_ZONE, "other")

            # Store NZ config (retailer + zone) for options flow to pick up later
            self._nz_config = {
                CONF_NZ_RETAILER: retailer,
                CONF_NZ_DISTRIBUTION_ZONE: zone,
            }

            # Route to battery system selection
            return await self.async_step_battery_system()

        return self.async_show_form(
            step_id="nz_retailer",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_NZ_RETAILER, default="octopus_nz"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in NZ_RETAILERS.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(CONF_NZ_DISTRIBUTION_ZONE, default="vector"): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in NZ_DISTRIBUTION_ZONES.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    async def async_step_site_selection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle site selection for both Amber and Tesla."""
        errors: dict[str, str] = {}

        # Determine if we should show Amber-specific options
        # Show only if: not AEMO-only mode AND we have Amber sites AND not Flow Power (which handles settings separately)
        has_amber_sites = bool(self._amber_sites)
        is_flow_power = self._selected_electricity_provider == "flow_power"
        show_amber_options = (
            not self._aemo_only_mode and has_amber_sites and not is_flow_power
        )

        if user_input is not None:
            try:
                gateway_ip = normalize_powerwall_gateway_host(
                    user_input.get(CONF_POWERWALL_LOCAL_IP)
                )
            except ValueError:
                errors[CONF_POWERWALL_LOCAL_IP] = "powerwall_gateway_invalid"
            else:
                # Handle Amber site selection (only if we have Amber sites)
                amber_site_id = None
                if has_amber_sites:
                    amber_site_id = user_input.get(CONF_AMBER_SITE_ID)
                    if not amber_site_id:
                        # Auto-select: prefer active site, or fall back to first site
                        active_sites = [
                            s
                            for s in self._amber_sites
                            if s.get("status") == "active"
                        ]
                        if len(active_sites) == 1:
                            amber_site_id = active_sites[0]["id"]
                            _LOGGER.info(
                                f"Auto-selected single active Amber site: {amber_site_id}"
                            )
                        elif len(self._amber_sites) == 1:
                            amber_site_id = self._amber_sites[0]["id"]
                            _LOGGER.info(
                                f"Auto-selected single Amber site: {amber_site_id}"
                            )

                # Store site selection data
                self._site_data = {
                    CONF_TESLA_ENERGY_SITE_ID: user_input[
                        CONF_TESLA_ENERGY_SITE_ID
                    ],
                }
                if gateway_ip:
                    self._site_data[CONF_POWERWALL_LOCAL_IP] = gateway_ip

                # Add Amber site if we have one
                if amber_site_id:
                    self._site_data[CONF_AMBER_SITE_ID] = amber_site_id

                # For Amber provider (not Flow Power), get settings from this form
                if show_amber_options:
                    self._site_data[CONF_AUTO_SYNC_ENABLED] = user_input.get(
                        CONF_AUTO_SYNC_ENABLED, True
                    )
                    self._site_data[CONF_AMBER_FORECAST_TYPE] = user_input.get(
                        CONF_AMBER_FORECAST_TYPE, "predicted"
                    )
                    self._site_data[CONF_BATTERY_CURTAILMENT_ENABLED] = (
                        user_input.get(CONF_BATTERY_CURTAILMENT_ENABLED, False)
                    )
                elif self._aemo_only_mode:
                    # AEMO-only mode doesn't use Amber sync
                    self._site_data[CONF_AUTO_SYNC_ENABLED] = False
                # For Flow Power, these settings are already in _flow_power_data

                # If the user picked Teslemetry as the EV provider but Teslemetry
                # isn't installed in HA, prompt for an API token before finalising.
                if getattr(self, "_tesla_ev_needs_teslemetry_token", False):
                    return await self.async_step_tesla_ev_teslemetry_token()

                # Go directly to creating the entry (skip later setup steps).
                return self._create_final_entry()

        data_schema_dict: dict[vol.Marker, Any] = {}

        if self._tesla_sites:
            # Build Tesla site options from Teslemetry API response
            tesla_site_options = [
                SelectOptionDict(
                    value=str(site.get("energy_site_id")),
                    label=f"{site.get('site_name', 'Tesla Energy Site ' + str(site.get('energy_site_id')))} ({site.get('energy_site_id')})",
                )
                for site in self._tesla_sites
            ]

            data_schema_dict[vol.Required(CONF_TESLA_ENERGY_SITE_ID)] = SelectSelector(
                SelectSelectorConfig(
                    options=tesla_site_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

            # Optional gateway LAN IP for direct local features (snapshot
            # polling, automated curtailment, fast operation-mode toggles).
            # Pairing itself is cloud-based (Fleet API key registration);
            # gateway control uses RSA signing — no password required.
            data_schema_dict[vol.Optional(CONF_POWERWALL_LOCAL_IP, default="")] = str
        else:
            # No sites found - should not happen if validation worked
            _LOGGER.error("No Tesla energy sites found in Teslemetry account")
            return self.async_abort(reason="no_energy_sites")

        # Only add Amber-specific options for Amber provider with Amber sites
        if show_amber_options:
            # Build Amber site options with status indicator
            amber_site_list: list[SelectOptionDict] = []
            default_amber_site = None
            for site in self._amber_sites:
                site_id = site["id"]
                site_nmi = site.get("nmi", site_id)
                site_status = site.get("status", "unknown")

                # Add status indicator to help users identify active vs closed sites
                if site_status == "active":
                    label = f"{site_nmi} (Active)"
                    if default_amber_site is None:
                        default_amber_site = site_id
                elif site_status == "closed":
                    label = f"{site_nmi} (Closed)"
                else:
                    label = f"{site_nmi} ({site_status})"

                amber_site_list.append(SelectOptionDict(value=site_id, label=label))

            # Always show Amber site selection dropdown (so user can see status)
            if amber_site_list:
                data_schema_dict[
                    vol.Required(CONF_AMBER_SITE_ID, default=default_amber_site)
                ] = SelectSelector(
                    SelectSelectorConfig(
                        options=amber_site_list,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )

            data_schema_dict[vol.Optional(CONF_AUTO_SYNC_ENABLED, default=True)] = BooleanSelector()
            data_schema_dict[
                vol.Optional(CONF_AMBER_FORECAST_TYPE, default="predicted")
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value="predicted", label="Predicted (Default)"),
                        SelectOptionDict(value="low", label="Low (Lower prices expected)"),
                        SelectOptionDict(value="high", label="High (Higher prices expected)"),
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
            data_schema_dict[
                vol.Optional(CONF_BATTERY_CURTAILMENT_ENABLED, default=False)
            ] = BooleanSelector()
        elif has_amber_sites and is_flow_power:
            # Flow Power with Amber pricing - show Amber site selection only
            amber_site_list_fp: list[SelectOptionDict] = []
            default_amber_site = None
            for site in self._amber_sites:
                site_id = site["id"]
                site_nmi = site.get("nmi", site_id)
                site_status = site.get("status", "unknown")
                if site_status == "active":
                    label = f"{site_nmi} (Active)"
                    if default_amber_site is None:
                        default_amber_site = site_id
                elif site_status == "closed":
                    label = f"{site_nmi} (Closed)"
                else:
                    label = f"{site_nmi} ({site_status})"
                amber_site_list_fp.append(SelectOptionDict(value=site_id, label=label))

            if amber_site_list_fp:
                data_schema_dict[
                    vol.Required(CONF_AMBER_SITE_ID, default=default_amber_site)
                ] = SelectSelector(
                    SelectSelectorConfig(
                        options=amber_site_list_fp,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )

        data_schema = vol.Schema(data_schema_dict)

        return self.async_show_form(
            step_id="site_selection",
            data_schema=data_schema,
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> PowerSyncOptionsFlow:
        """Get the options flow for this handler."""
        return PowerSyncOptionsFlow()


# Collapsible groups on the setup optimization screen. They must match the
# section_fields map in _async_step_optimization (checked by tests).
OPTIMIZATION_SECTION_FIELDS: dict[str, frozenset[str]] = {
    "core_goals": frozenset({
        CONF_OPTIMIZATION_PROVIDER,
        CONF_OPTIMIZATION_ENABLED,
        CONF_BATTERY_GOAL,
        CONF_DAILY_SUPPLY_CHARGE,
        CONF_COST_NEUTRAL_DAILY_TARGET,
        CONF_CHARGE_BY_TIME_ENABLED,
        CONF_CHARGE_BY_TIME_TARGET_TIME,
        CONF_CHARGE_BY_TIME_TARGET_SOC,
    }),
    "reserve_controls": frozenset({
        CONF_OPTIMIZATION_BACKUP_RESERVE,
        CONF_OPTIMIZATION_AUTO_APPLY_RESERVE,
        CONF_HARDWARE_BACKUP_RESERVE,
    }),
    "battery_forecast_inputs": frozenset({
        CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA,
        CONF_AMBER_FORECAST_CONFIDENCE_ENABLED,
        CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
        CONF_OPTIMIZATION_MAX_CHARGE_W,
        CONF_OPTIMIZATION_MAX_DISCHARGE_W,
        CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING,
        CONF_OPTIMIZATION_LOAD_ENTITY,
        CONF_OPTIMIZATION_EV_INTEGRATION,
        CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY,
    }),
    # Planning-only backup / V2X allowance. Kept in its own collapsed group so
    # sites without a backup source or bidirectional EV never see it as active.
    "backup_v2x": frozenset({
        CONF_OPTIMIZATION_BACKUP_ENERGY_WH,
        CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
        CONF_OPTIMIZATION_BACKUP_ENERGY_START,
        CONF_OPTIMIZATION_BACKUP_ENERGY_END,
    }),
    "grid_charging": frozenset({
        CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
        CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE,
        CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP,
        CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS,
    }),
    "battery_export": frozenset({
        CONF_OPTIMIZATION_MIN_EXPORT_PRICE,
    }),
    "site_dispatch": frozenset({
        CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
        CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED,
        CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
        CONF_TESLA_FORCE_DISCHARGE_BUY_PRICE,
        CONF_TESLA_FORCE_DISCHARGE_SELL_PRICE,
        CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED,
        CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED,
        CONF_OPTIMIZATION_DISABLE_IDLE,
        CONF_MONITORING_MODE,
        CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
    }),
    "ai_explanations": frozenset({
        CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER,
        CONF_OPTIMIZATION_AI_SUMMARY_API_KEY,
        CONF_OPTIMIZATION_AI_SUMMARY_CLEAR_API_KEY,
        CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT,
        CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL,
        CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_TIMEOUT,
        CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL,
        CONF_OPTIMIZATION_AI_SUMMARY_OPENAI_MODEL,
        CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH,
        CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH_INTERVAL,
    }),
}


def _flatten_optimization_sections(user_input: dict[str, Any]) -> dict[str, Any]:
    """Return optimization form input with section values lifted to the top level."""
    flat: dict[str, Any] = {}
    for key, value in user_input.items():
        if key in OPTIMIZATION_SECTION_FIELDS and isinstance(value, dict):
            flat.update(value)
        else:
            flat[key] = value
    return flat


def _group_optimization_schema(schema_fields: dict[Any, Any]) -> dict[Any, Any]:
    """Group setup optimization fields into sections; unknown fields stay visible."""
    placed = set().union(*OPTIMIZATION_SECTION_FIELDS.values())
    grouped: dict[Any, Any] = {
        marker: value for marker, value in schema_fields.items()
        if marker.schema not in placed
    }
    for section_name, fields in OPTIMIZATION_SECTION_FIELDS.items():
        section_schema = {
            marker: value for marker, value in schema_fields.items()
            if marker.schema in fields
        }
        if section_schema:
            grouped[vol.Required(section_name)] = section(
                vol.Schema(section_schema),
                {"collapsed": section_name != "core_goals"},
            )
    return grouped


# Collapsible groups on the Amber options screen (stored keys unchanged).
AMBER_OPTIONS_SECTIONS: dict[str, frozenset[str]] = {
    "export_boost": frozenset({
        CONF_EXPORT_BOOST_ENABLED,
        CONF_EXPORT_PRICE_OFFSET,
        CONF_EXPORT_MIN_PRICE,
        CONF_EXPORT_BOOST_START,
        CONF_EXPORT_BOOST_END,
        CONF_EXPORT_BOOST_THRESHOLD,
    }),
    "chip_mode": frozenset({
        CONF_CHIP_MODE_ENABLED,
        CONF_CHIP_MODE_START,
        CONF_CHIP_MODE_END,
        CONF_CHIP_MODE_THRESHOLD,
    }),
}


def _flatten_form_sections(
    user_input: dict[str, Any], sections: dict[str, frozenset[str]]
) -> dict[str, Any]:
    """Return form input with the given sections' values lifted to the top level."""
    flat: dict[str, Any] = {}
    for key, value in user_input.items():
        if key in sections and isinstance(value, dict):
            flat.update(value)
        else:
            flat[key] = value
    return flat


def _group_form_sections(
    schema_fields: dict[Any, Any],
    sections: dict[str, frozenset[str]],
    expanded: set[str],
) -> dict[Any, Any]:
    """Move fields into collapsible sections; other fields stay at the top."""
    placed = set().union(*sections.values())
    grouped: dict[Any, Any] = {
        marker: value for marker, value in schema_fields.items()
        if marker.schema not in placed
    }
    for section_name, fields in sections.items():
        section_schema = dict(sorted(
            (
                (marker, value) for marker, value in schema_fields.items()
                if marker.schema in fields
            ),
            key=lambda item: not item[0].schema.endswith("_enabled"),
        ))
        if section_schema:
            grouped[vol.Required(section_name)] = section(
                vol.Schema(section_schema),
                {"collapsed": section_name not in expanded},
            )
    return grouped


_EV_CHARGING_TOP_LEVEL_FIELDS = frozenset({
    CONF_EV_CHARGING_ENABLED, CONF_EV_PROVIDER, CONF_EV_PAUSE_DURING_GRID_OUTAGE,
    CONF_EV_STOP_ALL_DURING_GRID_OUTAGE,
})

# Collapsible groups on the options EV charging screen. Stored option keys are
# unchanged; sections only nest the submitted form data.
EV_CHARGING_SECTIONS: dict[str, frozenset[str]] = {
    "tesla_esphome_ble": frozenset({
        CONF_TESLA_BLE_ENTITY_PREFIX,
        CONF_TESLA_BLE_VEHICLE_MAPPING,
    }),
    "ocpp_charger": frozenset({CONF_OCPP_ENABLED, CONF_OCPP_PORT}),
    "zaptec_charger": frozenset({
        CONF_ZAPTEC_CHARGER_ENTITY,
        CONF_ZAPTEC_INSTALLATION_ID,
        CONF_ZAPTEC_STANDALONE_ENABLED,
    }),
    "generic_charger": frozenset({
        CONF_GENERIC_CHARGER_ENABLED,
        CONF_GENERIC_CHARGER_SWITCH_ENTITY,
        CONF_GENERIC_CHARGER_AMPS_ENTITY,
        CONF_GENERIC_CHARGER_STATUS_ENTITY,
        CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV,
        CONF_GENERIC_CHARGER_POWER_ENTITY,
        CONF_GENERIC_CHARGER_SOC_ENTITY,
        CONF_GENERIC_CHARGER_SOC_ENTITY_2,
        CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
        CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH,
    }),
    "sigenergy_charger": frozenset({
        CONF_SIGENERGY_CHARGER_ENABLED,
        CONF_SIGENERGY_BACKUP_STOP_ENABLED,
        CONF_SIGENERGY_CHARGER_TYPE,
        CONF_SIGENERGY_CHARGER_HOST,
        CONF_SIGENERGY_CHARGER_PORT,
        CONF_SIGENERGY_CHARGER_SLAVE_ID,
        CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY,
        CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY,
    }),
}


def _flatten_ev_charging_sections(user_input: dict[str, Any]) -> dict[str, Any]:
    """Return EV charging form input with section values lifted to the top level."""
    flat: dict[str, Any] = {}
    for key, value in user_input.items():
        if key in EV_CHARGING_SECTIONS and isinstance(value, dict):
            flat.update(value)
        else:
            flat[key] = value
    return flat


def _ev_charging_expanded_sections(
    values: dict[str, Any], errors: dict[str, str]
) -> set[str]:
    """Expand sections that are in use or hold a validation error."""
    expanded = {
        name for name, fields in EV_CHARGING_SECTIONS.items()
        if fields & set(errors)
    }
    if values.get(CONF_EV_PROVIDER) in (EV_PROVIDER_TESLA_BLE, EV_PROVIDER_BOTH):
        expanded.add("tesla_esphome_ble")
    if values.get(CONF_OCPP_ENABLED):
        expanded.add("ocpp_charger")
    if values.get(CONF_ZAPTEC_CHARGER_ENTITY) or values.get(CONF_ZAPTEC_STANDALONE_ENABLED):
        expanded.add("zaptec_charger")
    if values.get(CONF_GENERIC_CHARGER_ENABLED):
        expanded.add("generic_charger")
    if values.get(CONF_SIGENERGY_CHARGER_ENABLED) or values.get(CONF_SIGENERGY_BACKUP_STOP_ENABLED):
        expanded.add("sigenergy_charger")
    return expanded


class PowerSyncOptionsFlow(AmberOptionsMixin, config_entries.OptionsFlow):
    """Handle options flow for PowerSync."""

    async def async_step_amber_smartshift(self, user_input=None):
        return await AmberOptionsMixin.async_step_amber_smartshift(self, user_input)

    async def _restore_owned_curtailment_limits(self) -> None:
        """Restore curtailment limits PowerSync has marked active."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id, {}
        )
        if not entry_data:
            return

        async def _restore_controller(
            label: str,
            coord_key: str,
            state_key: str,
            *extra_state_keys: str,
            restore_when_state_lost: bool = False,
        ) -> None:
            was_curtailed = entry_data.get(state_key) == "curtailed"
            if not was_curtailed and not restore_when_state_lost:
                return

            coord = entry_data.get(coord_key)
            controller = getattr(coord, "_controller", coord)
            if not controller or not hasattr(controller, "restore"):
                _LOGGER.warning(
                    "%s curtailment was active but no restore controller is available",
                    label,
                )
                return

            try:
                success = await controller.restore()
            except Exception as err:
                _LOGGER.error("%s curtailment restore failed: %s", label, err)
                return

            if success:
                entry_data[state_key] = "normal"
                for key in extra_state_keys:
                    entry_data.pop(key, None)
                if was_curtailed:
                    _LOGGER.info(
                        "Solar curtailment disabled - restored %s export limit",
                        label,
                    )
                else:
                    _LOGGER.info(
                        "Solar curtailment disabled - restored %s export limit "
                        "(curtailment state was not marked active)",
                        label,
                    )
            else:
                _LOGGER.error("%s curtailment restore returned false", label)

        await _restore_controller(
            "Sigenergy",
            "sigenergy_coordinator",
            "sigenergy_curtailment_state",
            "_last_sigenergy_curtailment_reapply",
        )
        await _restore_controller(
            "AlphaESS",
            "alphaess_coordinator",
            "alphaess_curtailment_state",
        )
        await _restore_controller(
            "GoodWe",
            "goodwe_coordinator",
            "goodwe_curtailment_state",
            "_last_goodwe_curtailment_reapply",
            restore_when_state_lost=True,
        )

        if entry_data.get("solplanet_curtailment_restore_state"):
            restore = entry_data.get("restore_solplanet_curtailment")
            if not callable(restore):
                _LOGGER.error(
                    "Solplanet meter curtailment is pending but no restore handler is available"
                )
            else:
                try:
                    success = await restore()
                except Exception as err:
                    _LOGGER.error("Solplanet meter curtailment restore failed: %s", err)
                else:
                    if not success:
                        _LOGGER.error("Solplanet meter curtailment restore returned false")
                    else:
                        _LOGGER.info(
                            "Solar curtailment disabled - restored Solplanet meter limit"
                        )

        if entry_data.get("foxess_curtailment_state") == "curtailed":
            fc = entry_data.get("foxess_coordinator")
            controller = getattr(fc, "_controller", fc)
            restore = (
                getattr(fc, "restore_curtailment", None)
                or getattr(controller, "restore", None)
            )
            if restore:
                try:
                    success = await restore()
                except Exception as err:
                    _LOGGER.error("FoxESS curtailment restore failed: %s", err)
                else:
                    if success:
                        entry_data["foxess_curtailment_state"] = "normal"
                        entry_data.pop("_last_foxess_curtailment_reapply", None)
                        _LOGGER.info(
                            "Solar curtailment disabled - restored FoxESS export control"
                        )
                    else:
                        _LOGGER.error("FoxESS curtailment restore returned false")
            else:
                _LOGGER.warning(
                    "FoxESS curtailment was active but no restore controller is available"
                )

        if entry_data.get("solaredge_curtailment_state") == "curtailed":
            controller = entry_data.get("solaredge_controller")
            coordinator = entry_data.get("solaredge_coordinator")
            if controller and hasattr(controller, "restore") and coordinator:
                async def restore_solaredge():
                    try:
                        return await controller.restore()
                    finally:
                        await controller.disconnect()

                try:
                    success = await coordinator.run_external_mutation(
                        restore_solaredge, automatic=True
                    )
                except Exception as err:
                    _LOGGER.error("SolarEdge curtailment restore failed: %s", err)
                else:
                    if success:
                        entry_data["solaredge_curtailment_state"] = "normal"
                        _LOGGER.info(
                            "Solar curtailment disabled - restored SolarEdge active power"
                        )
                    else:
                        _LOGGER.error("SolarEdge curtailment restore returned false")
            else:
                _LOGGER.warning(
                    "SolarEdge curtailment was active but no restore controller is available"
                )

        if entry_data.get("sungrow_curtailment_state") == "curtailed":
            sungrow_coord = entry_data.get("sungrow_coordinator")
            if sungrow_coord and hasattr(sungrow_coord, "set_export_limit"):
                try:
                    restore = getattr(
                        sungrow_coord, "restore_curtailment_export_limit", None
                    )
                    success = (
                        await restore()
                        if callable(restore)
                        else await sungrow_coord.set_export_limit(None)
                    )
                except Exception as err:
                    _LOGGER.error("Sungrow curtailment restore failed: %s", err)
                else:
                    if success:
                        entry_data["sungrow_curtailment_state"] = "normal"
                        entry_data["sungrow_power_limit_w"] = None
                        _LOGGER.info(
                            "Solar curtailment disabled - restored Sungrow export limit"
                        )
                    else:
                        _LOGGER.error("Sungrow curtailment restore returned false")
            else:
                _LOGGER.warning(
                    "Sungrow curtailment was active but no export-limit coordinator is available"
                )

        if entry_data.get("inverter_last_state") == "curtailed":
            controller = entry_data.get("inverter_controller")
            if controller and hasattr(controller, "restore"):
                try:
                    import inspect

                    restore_sig = inspect.signature(controller.restore)
                    if "verify" in restore_sig.parameters:
                        success = await controller.restore(verify=False)
                    else:
                        success = await controller.restore()
                except Exception as err:
                    _LOGGER.error("AC inverter curtailment restore failed: %s", err)
                else:
                    if success:
                        entry_data["inverter_last_state"] = "running"
                        entry_data["inverter_power_limit_w"] = None
                        _LOGGER.info(
                            "Solar curtailment disabled - restored AC inverter"
                        )
                    else:
                        _LOGGER.error("AC inverter curtailment restore returned false")
            else:
                _LOGGER.warning(
                    "AC inverter curtailment was active but no restore controller is available"
                )

    async def _restore_export_rule(self) -> None:
        """Restore active curtailment controls when curtailment is disabled."""
        await self._restore_owned_curtailment_limits()

        battery_system = self._get_option(CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA)
        if battery_system != BATTERY_SYSTEM_TESLA:
            return

        site_id = self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID)
        if not site_id:
            _LOGGER.warning("Cannot restore export rule - no Tesla site ID configured")
            return

        # Determine API provider and get token
        api_provider = self.config_entry.data.get(
            CONF_TESLA_API_PROVIDER, TESLA_PROVIDER_TESLEMETRY
        )

        if api_provider == TESLA_PROVIDER_FLEET_API:
            # Try to get Fleet API token from Tesla Fleet integration
            tesla_fleet_entries = self.hass.config_entries.async_entries("tesla_fleet")
            api_token = None
            for tesla_entry in tesla_fleet_entries:
                if tesla_entry.state == ConfigEntryState.LOADED:
                    try:
                        if CONF_TOKEN in tesla_entry.data:
                            token_data = tesla_entry.data[CONF_TOKEN]
                            if CONF_ACCESS_TOKEN in token_data:
                                api_token = token_data[CONF_ACCESS_TOKEN]
                                break
                    except Exception:
                        pass
            if not api_token:
                _LOGGER.error(
                    "Cannot restore export rule - Fleet API token not available"
                )
                return
            base_url = self.config_entry.data.get(CONF_FLEET_API_BASE_URL, FLEET_API_BASE_URL)
        elif api_provider == TESLA_PROVIDER_POWERSYNC:
            # PowerSync.cc proxy users store their `psync_...` token in the
            # same CONF_TESLEMETRY_API_TOKEN slot, but it must be sent to
            # the PowerSync proxy base URL, not the Teslemetry base URL.
            # Prior code fell through to the `else` branch and hit the
            # wrong endpoint — the call always 401'd silently and the
            # export rule was never restored after curtailment.
            # Guard `.startswith` with `isinstance(api_token, str)` so a
            # non-string truthy value from storage doesn't raise
            # AttributeError before the try block below.
            api_token = self.config_entry.data.get(CONF_TESLEMETRY_API_TOKEN)
            if not isinstance(api_token, str) or not api_token.startswith("psync_"):
                _LOGGER.error(
                    "Cannot restore export rule - PowerSync token missing or "
                    "not a valid psync_ token"
                )
                return
            base_url = POWERSYNC_API_BASE_URL
        else:
            # Teslemetry
            api_token = self.config_entry.data.get(CONF_TESLEMETRY_API_TOKEN)
            if not api_token:
                _LOGGER.error(
                    "Cannot restore export rule - Teslemetry API token not configured"
                )
                return
            base_url = TESLEMETRY_API_BASE_URL

        try:
            from .powerwall_control_http import controlled_session
            runtime = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
            def current():
                latest = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
                manager = latest.get("network_envelope_manager") if isinstance(latest, dict) else None
                return (
                    latest is runtime and runtime is not None
                    and str(self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID)) == str(site_id)
                    and not runtime.get("aemo_dispatch_stopping")
                    and not runtime.get("_monitoring_handoff_active")
                    and (manager is None or manager.snapshot.mode == "off")
                )
            session = controlled_session(
                self.hass, async_get_clientsession(self.hass), is_current=current,
                entry_id=self.config_entry.entry_id,
                identity=lambda: self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID),
            )
            headers = {
                "Authorization": f"Bearer {api_token}",
                "Content-Type": "application/json",
            }
            url = f"{base_url}/api/1/energy_sites/{site_id}/grid_import_export"

            async with session.post(
                url,
                headers=headers,
                json={"customer_preferred_export_rule": "battery_ok"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status == 200:
                    _LOGGER.info(
                        "✅ Solar curtailment disabled - restored export rule to 'battery_ok'"
                    )
                else:
                    error_text = await response.text()
                    _LOGGER.error(
                        f"Failed to restore export rule: {response.status} - {error_text}"
                    )
        except Exception as e:
            _LOGGER.error(f"Error restoring export rule: {e}")

    def _get_option(self, key: str, default: Any = None) -> Any:
        """Get option value with fallback to data for backwards compatibility."""
        return self.config_entry.options.get(
            key, self.config_entry.data.get(key, default)
        )

    def _effective_battery_system(self) -> str:
        """Return the configured battery/control method."""
        return self._get_option(CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA)

    def _schedule_entry_reload(self) -> None:
        """Reload the entry after structural connection changes."""
        self.hass.async_create_task(
            self.hass.config_entries.async_reload(self.config_entry.entry_id)
        )

    def _save_battery_system_selection(self, battery_system: str) -> None:
        """Persist the selected battery/control method in data and options.

        Popping every OTHER brand's connection/detection keys is essential: the
        per-brand save helpers merge additively, so without this a stale
        CONF_SUNGROW_HOST (etc.) would survive a Sungrow -> GoodWe switch and let
        the runtime dispatch build the wrong coordinator against a dead endpoint.
        """
        new_data = dict(self.config_entry.data)
        new_options = dict(self.config_entry.options)
        new_data[CONF_BATTERY_SYSTEM] = battery_system
        new_options[CONF_BATTERY_SYSTEM] = battery_system

        for brand, keys in BATTERY_SYSTEM_CONNECTION_KEYS.items():
            if brand == battery_system:
                continue
            for key in keys:
                new_data.pop(key, None)
                new_options.pop(key, None)

        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data=new_data,
            options=new_options,
        )

    def _save_connection_and_reload(
        self,
        data_updates: dict[str, Any],
        option_updates: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Persist connection/configuration changes and reload the integration."""
        new_data = dict(self.config_entry.data)
        new_options = dict(self.config_entry.options)
        new_data.update(data_updates)
        new_options.update(option_updates if option_updates is not None else data_updates)
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data=new_data,
            options=new_options,
        )
        self._schedule_entry_reload()
        return self.async_create_entry(title="", data=new_options)

    async def _save_connection_profile_and_reload(
        self,
        data_updates: dict[str, Any],
    ) -> FlowResult:
        """Restore the old route, then atomically persist a profile change."""
        old_profile = resolve_connection_profile(
            self.config_entry.data,
            self.config_entry.options,
            self._effective_battery_system(),
        )
        next_profile = resolve_connection_profile(
            {**self.config_entry.data, **data_updates},
            {**self.config_entry.options, **data_updates},
            self._effective_battery_system(),
        )
        route_changed = old_profile.profile_id != next_profile.profile_id or any(
            data_updates.get(key) != self._get_option(key)
            for key in (
                CONF_BATTERY_CONNECTION_PROFILE,
                CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID,
                CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY,
                CONF_SUNGROW_CONNECTION_TYPE,
                CONF_FOXESS_CONNECTION_TYPE,
                CONF_ALPHAESS_CONNECTION_TYPE,
                CONF_ANKER_SOLIX_CONNECTION_TYPE,
                CONF_GOODWE_EMS_CONTROL_MODE,
            )
        )
        handoff_started = False
        if route_changed and not old_profile.monitoring_only:
            runtime = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
            restore_meter = runtime.get("restore_solplanet_curtailment")
            if restore_meter and not await restore_meter(stop=True):
                return self.async_abort(reason="solplanet_curtailment_restore_pending")
            try:
                await async_prepare_monitoring_handoff(
                    self.hass,
                    self.config_entry,
                )
                handoff_started = True
            except Exception as err:
                finish_monitoring_handoff(self.hass, self.config_entry)
                _LOGGER.warning(
                    "Battery connection profile remained '%s' because control "
                    "cleanup failed: %s",
                    old_profile.profile_id,
                    err,
                )
                return self.async_abort(reason="monitoring_cleanup_failed")
        try:
            return self._save_connection_and_reload(data_updates)
        finally:
            if handoff_started:
                finish_monitoring_handoff(self.hass, self.config_entry)

    def _electricity_provider(self) -> str:
        """Return the configured electricity provider."""
        pending_provider = getattr(self, "_provider", None)
        if pending_provider:
            return pending_provider
        return self._get_option(CONF_ELECTRICITY_PROVIDER, "amber")

    def _selector_unit(self, unit_kind: str = "minor_rate") -> str:
        """Return a provider-aware unit label for options selectors."""
        return selector_unit_for_provider(
            self._electricity_provider(),
            self.hass,
            unit_kind,
        )

    def _currency(self) -> str:
        """Return the configured currency."""
        return currency_for_provider(self._electricity_provider(), self.hass)

    def _globird_plan_schema(self, current: dict[str, Any] | None = None) -> vol.Schema:
        """Build the GloBird plan selector schema."""
        return _build_globird_plan_schema(
            current,
            rate_unit=self._selector_unit(),
            currency_unit=self._currency(),
        )

    def _save_and_finish(self, section_data: dict[str, Any]) -> FlowResult:
        """Save a single section's data merged with existing options and finish."""
        final = dict(self.config_entry.options)
        final.update(section_data)
        self._apply_legacy_data_key_removals()
        pending_amber_token = getattr(self, "_pending_amber_token", None)
        pending_amber_site_id = getattr(self, "_pending_amber_site_id", None)
        if pending_amber_token or pending_amber_site_id:
            new_data = dict(self.config_entry.data)
            if pending_amber_token:
                new_data[CONF_AMBER_API_TOKEN] = pending_amber_token
            if pending_amber_site_id:
                new_data[CONF_AMBER_SITE_ID] = pending_amber_site_id
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data=new_data,
            )
            self._pending_amber_token = None
            self._pending_amber_site_id = None
        return self.async_create_entry(title="", data=final)

    def _remove_legacy_data_keys(self, keys: tuple[str, ...]) -> None:
        """Mark option-owned keys for removal from legacy config entry data."""
        pending = set(getattr(self, "_legacy_data_keys_to_remove", ()))
        pending.update(keys)
        self._legacy_data_keys_to_remove = tuple(sorted(pending))

    def _apply_legacy_data_key_removals(self) -> None:
        """Remove pending option-owned keys from legacy config entry data."""
        keys = getattr(self, "_legacy_data_keys_to_remove", ())
        if not keys:
            return
        new_data = dict(self.config_entry.data)
        for key in keys:
            new_data.pop(key, None)
        if new_data != self.config_entry.data:
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data=new_data,
            )

    def _remove_legacy_sungrow_dual_options(
        self,
        data: dict[str, Any],
        options: dict[str, Any],
    ) -> None:
        """Remove retired dual-Sungrow configuration keys."""
        for key in SUNGROW_LEGACY_DUAL_KEYS:
            data.pop(key, None)
            options.pop(key, None)

    def _sungrow_ac_inverter_conflicts(
        self,
        sungrow_host: str,
        sungrow_port: int,
        sungrow_slave_id: int,
    ) -> bool:
        """Return whether an enabled Sungrow AC path reuses this endpoint."""
        if not self._get_option(CONF_AC_INVERTER_CURTAILMENT_ENABLED, False):
            return False
        if self._get_option(CONF_INVERTER_BRAND, "") != "sungrow":
            return False

        inverter_host = str(self._get_option(CONF_INVERTER_HOST, "")).strip()
        inverter_port = self._get_option(
            CONF_INVERTER_PORT,
            DEFAULT_INVERTER_PORT,
        )
        inverter_slave_id = self._get_option(
            CONF_INVERTER_SLAVE_ID,
            DEFAULT_INVERTER_SLAVE_ID,
        )
        try:
            return (
                inverter_host == str(sungrow_host).strip()
                and int(inverter_port) == int(sungrow_port)
                and int(inverter_slave_id) == int(sungrow_slave_id)
            )
        except (TypeError, ValueError):
            return False

    def _has_weather_entities(self) -> bool:
        """Return whether HA currently exposes any weather entities."""
        try:
            return bool(self.hass.states.async_all("weather"))
        except Exception as err:
            _LOGGER.debug("Unable to enumerate weather entities: %s", err)
            return False

    def _add_weather_entity_selector(self, schema_dict: dict[vol.Marker, Any]) -> None:
        """Add the optional HA weather entity selector only when it can be used."""
        current_weather_entity = _normalize_optional_entity(
            self._get_option(CONF_WEATHER_ENTITY, None)
        )
        if not current_weather_entity and not self._has_weather_entities():
            return

        selector_key = vol.Optional(
            CONF_WEATHER_ENTITY,
            description=(
                {"suggested_value": current_weather_entity}
                if current_weather_entity
                else None
            ),
        )
        schema_dict[selector_key] = EntitySelector(
            EntitySelectorConfig(domain="weather")
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show options menu -- user picks which section to reconfigure."""
        battery_system = self._effective_battery_system()

        # Build menu options based on current config
        # Everyday settings first; hardware and access settings follow.
        menu_options = ["pricing"]
        current_provider = self._get_option(CONF_ELECTRICITY_PROVIDER, "amber")
        if current_provider == "globird":
            menu_options.append("provider_portal")
        menu_options.extend([
            "optimization",
            "ev_charging",
            "ev_load_management",
            "battery_system",
            "battery_connection_profile",
        ])

        if battery_system == "amber_smartshift":
            menu_options.append("amber_smartshift")

        # Battery connection settings
        if battery_system == BATTERY_SYSTEM_TESLA:
            menu_options.append("tesla_connection")
        elif battery_system == BATTERY_SYSTEM_SIGENERGY:
            menu_options.append("sigenergy_connection")
        elif battery_system == BATTERY_SYSTEM_SUNGROW:
            menu_options.append("sungrow_connection")
        elif battery_system == BATTERY_SYSTEM_FOXESS:
            menu_options.append("foxess_connection_options")
        elif battery_system == BATTERY_SYSTEM_GOODWE:
            menu_options.append("goodwe_connection_options")
        elif battery_system == BATTERY_SYSTEM_ALPHAESS:
            menu_options.append("alphaess_connection")
        elif battery_system == BATTERY_SYSTEM_ESY_SUNHOME:
            menu_options.append("esy_sunhome_connection")
        elif battery_system == BATTERY_SYSTEM_SOLAX:
            menu_options.append("solax_battery_options")
        elif battery_system == BATTERY_SYSTEM_SAJ_H2:
            menu_options.append("saj_h2_connection")
        elif battery_system == BATTERY_SYSTEM_FRONIUS_RESERVA:
            menu_options.append("fronius_reserva_connection")
        elif battery_system == BATTERY_SYSTEM_NEOVOLT:
            menu_options.append("neovolt_connection")
        elif battery_system == BATTERY_SYSTEM_SOLPLANET:
            current_profile = resolve_connection_profile(
                self.config_entry.data,
                self.config_entry.options,
                battery_system,
            )
            if not current_profile.monitoring_only:
                menu_options.append("solplanet_connection")
        elif battery_system == BATTERY_SYSTEM_SOLAREDGE:
            menu_options.append("solaredge_connection")
        elif battery_system == BATTERY_SYSTEM_ANKER_SOLIX:
            menu_options.append("anker_solix")
        elif battery_system == BATTERY_SYSTEM_CUSTOM:
            menu_options.append("custom_battery")

        menu_options.extend(["optimizer_access", "advanced"])

        return self.async_show_menu(
            step_id="init",
            menu_options=menu_options,
        )

    async def async_step_display_currency(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose the non-converting display currency used by clients."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = user_input.get(CONF_DISPLAY_CURRENCY)
            if selected not in DISPLAY_CURRENCIES:
                errors[CONF_DISPLAY_CURRENCY] = "invalid_display_currency"
            else:
                # Keep this preference in options only: it must not alter a
                # provider's tariff input, stored prices, or optimizer units.
                return self._save_connection_and_reload(
                    {}, {CONF_DISPLAY_CURRENCY: selected}
                )

        current = self._get_option(
            CONF_DISPLAY_CURRENCY, DISPLAY_CURRENCY_AUTOMATIC
        )
        if current not in DISPLAY_CURRENCIES:
            current = DISPLAY_CURRENCY_AUTOMATIC
        return self.async_show_form(
            step_id="display_currency",
            data_schema=vol.Schema({
                vol.Required(CONF_DISPLAY_CURRENCY, default=current): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=DISPLAY_CURRENCY_AUTOMATIC,
                                label="Automatic (provider / Home Assistant)",
                            ),
                            *[
                                SelectOptionDict(value=currency, label=currency)
                                for currency in DISPLAY_CURRENCIES
                                if currency != DISPLAY_CURRENCY_AUTOMATIC
                            ],
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }),
            errors=errors,
        )

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show optional and specialist settings outside the main path."""
        menu_options = [
            "back",
            "display_currency",
            "network_export",
            "inverter",
            "solar_accounting",
            "curtailment",
            "demand_charges",
            "weather",
            "auto_update",
            "cloud_flow",
        ]
        if self._effective_battery_system() == BATTERY_SYSTEM_SUNGROW:
            menu_options.append("history_relink")

        if self._effective_battery_system() == "amber_smartshift":
            menu_options.remove("solar_accounting")

        return self.async_show_menu(
            step_id="advanced",
            menu_options=menu_options,
        )

    async def async_step_back(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Return from a nested options menu to the main settings menu."""
        return await self.async_step_init()

    @staticmethod
    def _network_export_power_state_valid(
        hass: HomeAssistant,
        entity_id: str,
        *,
        allow_negative: bool = False,
    ) -> bool:
        """Return whether an entity currently exposes finite W/kW power."""
        state = hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in (None, "", "unknown", "unavailable"):
            return False
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return False
        if value != value or value in (float("inf"), float("-inf")):
            return False
        if value < 0 and not allow_negative:
            return False
        unit = str((state.attributes or {}).get("unit_of_measurement") or "").lower()
        return unit in {"w", "kw", "watt", "watts", "kilowatt", "kilowatts"}

    def _network_export_active_source_error(self, entity_id: str) -> str | None:
        """Return an active-mode provenance error for a limit source."""
        from homeassistant.helpers import entity_registry as er

        registry_entry = er.async_get(self.hass).async_get(entity_id)
        if registry_entry is None:
            return "network_export_source_unregistered"
        platform = str(getattr(registry_entry, "platform", "") or "").lower()
        if platform in {"template", DOMAIN}:
            return "network_export_source_untrusted"
        if not getattr(registry_entry, "unique_id", None):
            return "network_export_source_untrusted"
        if not (
            getattr(registry_entry, "device_id", None)
            or getattr(registry_entry, "config_entry_id", None)
        ):
            return "network_export_source_untrusted"
        if getattr(registry_entry, "config_entry_id", None) == self.config_entry.entry_id:
            return "network_export_source_untrusted"
        return None

    async def async_step_network_export(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure a read-only SAPN/CSIP-AUS network export envelope."""
        from .network_envelope import NETWORK_EXPORT_ACTIVE_MODE_RELEASED

        errors: dict[str, str] = {}
        if user_input is not None:
            mode = str(user_input.get(CONF_NETWORK_EXPORT_MODE) or "off")
            limit_entity = str(
                user_input.get(CONF_NETWORK_EXPORT_LIMIT_ENTITY) or ""
            ).strip()
            pcc_entity = str(
                user_input.get(CONF_NETWORK_EXPORT_PCC_POWER_ENTITY) or ""
            ).strip()
            scope = str(
                user_input.get(CONF_NETWORK_EXPORT_SCOPE) or "aggregate_pcc"
            )
            phase_count = int(
                user_input.get(CONF_NETWORK_EXPORT_SITE_PHASE_COUNT) or 1
            )
            fallback_limit = user_input.get(CONF_NETWORK_EXPORT_FALLBACK_LIMIT_W)
            all_der_attested = bool(
                user_input.get(CONF_NETWORK_EXPORT_ALL_DER_ATTESTED, False)
            )

            if mode not in {"off", "monitoring", "active"}:
                errors[CONF_NETWORK_EXPORT_MODE] = "network_export_invalid_mode"
            elif mode == "active" and not NETWORK_EXPORT_ACTIVE_MODE_RELEASED:
                errors[CONF_NETWORK_EXPORT_MODE] = (
                    "network_export_active_release_pending"
                )
            elif mode != "off" and not limit_entity:
                errors[CONF_NETWORK_EXPORT_LIMIT_ENTITY] = (
                    "network_export_limit_required"
                )
            elif mode == "active":
                if fallback_limit is None:
                    errors[CONF_NETWORK_EXPORT_FALLBACK_LIMIT_W] = (
                        "network_export_fallback_required"
                    )
                elif not pcc_entity:
                    errors[CONF_NETWORK_EXPORT_PCC_POWER_ENTITY] = (
                        "network_export_pcc_required"
                    )
                elif not all_der_attested:
                    errors[CONF_NETWORK_EXPORT_ALL_DER_ATTESTED] = (
                        "network_export_der_attestation_required"
                    )
                elif phase_count > 1 and scope != "aggregate_pcc":
                    errors[CONF_NETWORK_EXPORT_SCOPE] = (
                        "network_export_aggregate_required"
                    )
                else:
                    source_error = self._network_export_active_source_error(
                        limit_entity
                    )
                    if source_error:
                        errors[CONF_NETWORK_EXPORT_LIMIT_ENTITY] = source_error
                    elif not self._network_export_power_state_valid(
                        self.hass, limit_entity
                    ):
                        errors[CONF_NETWORK_EXPORT_LIMIT_ENTITY] = (
                            "network_export_limit_invalid"
                        )
                    elif not self._network_export_power_state_valid(
                        self.hass, pcc_entity, allow_negative=True
                    ):
                        errors[CONF_NETWORK_EXPORT_PCC_POWER_ENTITY] = (
                            "network_export_pcc_invalid"
                        )

            if not errors:
                updates = {
                    CONF_NETWORK_EXPORT_MODE: mode,
                    CONF_NETWORK_EXPORT_LIMIT_ENTITY: limit_entity,
                    CONF_NETWORK_EXPORT_STATUS_ENTITY: str(
                        user_input.get(CONF_NETWORK_EXPORT_STATUS_ENTITY) or ""
                    ).strip(),
                    CONF_NETWORK_EXPORT_EXPIRY_ENTITY: str(
                        user_input.get(CONF_NETWORK_EXPORT_EXPIRY_ENTITY) or ""
                    ).strip(),
                    CONF_NETWORK_EXPORT_SCHEDULE_ENTITY: str(
                        user_input.get(CONF_NETWORK_EXPORT_SCHEDULE_ENTITY) or ""
                    ).strip(),
                    CONF_NETWORK_EXPORT_PCC_POWER_ENTITY: pcc_entity,
                    CONF_NETWORK_EXPORT_SCOPE: scope,
                    CONF_NETWORK_EXPORT_FALLBACK_LIMIT_W: (
                        int(round(float(fallback_limit)))
                        if fallback_limit is not None
                        else None
                    ),
                    CONF_NETWORK_EXPORT_SAFETY_MARGIN_W: int(
                        round(
                            float(
                                user_input.get(
                                    CONF_NETWORK_EXPORT_SAFETY_MARGIN_W, 250
                                )
                            )
                        )
                    ),
                    CONF_NETWORK_EXPORT_ALL_DER_ATTESTED: all_der_attested,
                    CONF_NETWORK_EXPORT_SITE_PHASE_COUNT: phase_count,
                }
                return self._save_connection_and_reload(updates)

        default_mode = self._get_option(CONF_NETWORK_EXPORT_MODE, "off")
        if default_mode == "active" and not NETWORK_EXPORT_ACTIVE_MODE_RELEASED:
            default_mode = "monitoring"
        mode_options = [
            SelectOptionDict(value="off", label="Off"),
            SelectOptionDict(
                value="monitoring",
                label="Monitoring only (recommended first)",
            ),
        ]
        if NETWORK_EXPORT_ACTIVE_MODE_RELEASED:
            mode_options.append(
                SelectOptionDict(
                    value="active",
                    label="Active export guard (advanced)",
                )
            )

        return self.async_show_form(
            step_id="network_export",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_NETWORK_EXPORT_MODE,
                        default=default_mode,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=mode_options,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_NETWORK_EXPORT_LIMIT_ENTITY,
                        default=self._get_option(
                            CONF_NETWORK_EXPORT_LIMIT_ENTITY, ""
                        ),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Optional(
                        CONF_NETWORK_EXPORT_STATUS_ENTITY,
                        default=self._get_option(
                            CONF_NETWORK_EXPORT_STATUS_ENTITY, ""
                        ),
                    ): EntitySelector(EntitySelectorConfig()),
                    vol.Optional(
                        CONF_NETWORK_EXPORT_EXPIRY_ENTITY,
                        default=self._get_option(
                            CONF_NETWORK_EXPORT_EXPIRY_ENTITY, ""
                        ),
                    ): EntitySelector(EntitySelectorConfig()),
                    vol.Optional(
                        CONF_NETWORK_EXPORT_SCHEDULE_ENTITY,
                        default=self._get_option(
                            CONF_NETWORK_EXPORT_SCHEDULE_ENTITY, ""
                        ),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Optional(
                        CONF_NETWORK_EXPORT_PCC_POWER_ENTITY,
                        default=self._get_option(
                            CONF_NETWORK_EXPORT_PCC_POWER_ENTITY, ""
                        ),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_NETWORK_EXPORT_SCOPE,
                        default=self._get_option(
                            CONF_NETWORK_EXPORT_SCOPE, "aggregate_pcc"
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value="aggregate_pcc",
                                    label="Aggregate connection point",
                                ),
                                SelectOptionDict(
                                    value="per_phase",
                                    label="Per-phase source (monitoring only)",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_NETWORK_EXPORT_FALLBACK_LIMIT_W,
                        description=(
                            {"suggested_value": self._get_option(
                                CONF_NETWORK_EXPORT_FALLBACK_LIMIT_W
                            )}
                            if self._get_option(
                                CONF_NETWORK_EXPORT_FALLBACK_LIMIT_W
                            ) is not None
                            else None
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=100000,
                            step=50,
                            unit_of_measurement="W",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_NETWORK_EXPORT_SAFETY_MARGIN_W,
                        default=self._get_option(
                            CONF_NETWORK_EXPORT_SAFETY_MARGIN_W, 250
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=250,
                            max=10000,
                            step=50,
                            unit_of_measurement="W",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_NETWORK_EXPORT_SITE_PHASE_COUNT,
                        default=self._get_option(
                            CONF_NETWORK_EXPORT_SITE_PHASE_COUNT, 1
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=3,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_NETWORK_EXPORT_ALL_DER_ATTESTED,
                        default=self._get_option(
                            CONF_NETWORK_EXPORT_ALL_DER_ATTESTED, False
                        ),
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
        )

    async def _route_to_battery_options(self, battery_system: str) -> FlowResult:
        """Route to the selected battery/control method options page."""
        if battery_system == "amber_smartshift":
            return await self.async_step_amber_smartshift()
        if battery_system == BATTERY_SYSTEM_TESLA:
            return await self.async_step_tesla_connection()
        if battery_system == BATTERY_SYSTEM_SIGENERGY:
            return await self.async_step_sigenergy_connection()
        if battery_system == BATTERY_SYSTEM_SUNGROW:
            return await self.async_step_sungrow_connection()
        if battery_system == BATTERY_SYSTEM_FOXESS:
            return await self.async_step_foxess_connection_options()
        if battery_system == BATTERY_SYSTEM_GOODWE:
            return await self.async_step_goodwe_connection_options()
        if battery_system == BATTERY_SYSTEM_ALPHAESS:
            return await self.async_step_alphaess_connection()
        if battery_system == BATTERY_SYSTEM_ESY_SUNHOME:
            return await self.async_step_esy_sunhome_connection()
        if battery_system == BATTERY_SYSTEM_SOLAX:
            return await self.async_step_solax_battery_options()
        if battery_system == BATTERY_SYSTEM_SAJ_H2:
            return await self.async_step_saj_h2_connection()
        if battery_system == BATTERY_SYSTEM_FRONIUS_RESERVA:
            return await self.async_step_fronius_reserva_connection()
        if battery_system == BATTERY_SYSTEM_NEOVOLT:
            return await self.async_step_neovolt_connection()
        if battery_system == BATTERY_SYSTEM_SOLPLANET:
            return await self.async_step_battery_connection_profile()
        if battery_system == BATTERY_SYSTEM_SOLAREDGE:
            return await self.async_step_solaredge_connection()
        if battery_system == BATTERY_SYSTEM_ANKER_SOLIX:
            return await self.async_step_anker_solix()
        if battery_system == BATTERY_SYSTEM_CUSTOM:
            return await self.async_step_custom_battery()
        return await self.async_step_tesla_connection()

    async def async_step_battery_system(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: choose or change battery/control method."""
        if user_input is not None:
            battery_system = user_input.get(
                CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA
            )
            if battery_system == self._effective_battery_system():
                return await self.async_step_init()
            native_amber = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {}).get("amber_smartshift_coordinator")
            if native_amber:
                await native_amber.restore_normal()
            if battery_system == "amber_smartshift":
                # Validate credentials and site before replacing the live backend.
                return await self.async_step_amber_smartshift()
            self._save_battery_system_selection(battery_system)
            return await self._route_to_battery_options(battery_system)

        return self.async_show_form(
            step_id="battery_system",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BATTERY_SYSTEM,
                        default=self._effective_battery_system(),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in BATTERY_SYSTEMS.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    async def async_step_battery_connection_profile(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select one validated connection bundle and upstream source."""
        battery_system = self._effective_battery_system()
        profiles = profiles_for_system(battery_system)
        current_profile = resolve_connection_profile(
            self.config_entry.data,
            self.config_entry.options,
            battery_system,
        )
        errors: dict[str, str] = {}

        accepted_domains = {
            domain for profile in profiles for domain in profile.upstream_domains
        }
        upstream_entries = [
            entry
            for domain in sorted(accepted_domains)
            for entry in self.hass.config_entries.async_entries(domain)
        ]

        if user_input is not None:
            profile_id = str(user_input.get(CONF_BATTERY_CONNECTION_PROFILE) or "")
            profile = PROFILE_REGISTRY.get(profile_id)
            selected_entry_id = str(
                user_input.get(CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID) or ""
            ).strip()
            anchor_entity = str(
                user_input.get(CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY) or ""
            ).strip()
            if profile is None or profile.battery_system != battery_system:
                errors[CONF_BATTERY_CONNECTION_PROFILE] = "invalid_connection_profile"
            elif profile.requires_upstream:
                if not selected_entry_id and len(upstream_entries) == 1:
                    selected_entry_id = upstream_entries[0].entry_id
                selected_entry = (
                    self.hass.config_entries.async_get_entry(selected_entry_id)
                    if selected_entry_id
                    else None
                )
                yaml_anchor_allowed = (
                    battery_system == BATTERY_SYSTEM_SUNGROW
                    and "modbus" in profile.upstream_domains
                )
                if selected_entry is None and not (yaml_anchor_allowed and anchor_entity):
                    errors[CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID] = (
                        "battery_integration_source_required"
                    )
                elif selected_entry is not None and selected_entry.domain not in profile.upstream_domains:
                    errors[CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID] = (
                        "battery_integration_source_mismatch"
                    )

                if not errors and (
                    profile.route_kind == "ha_monitoring"
                    or profile.profile_id in {"goodwe_ha", "solaredge_ha_only", "solplanet_control"}
                ):
                    catalog = discover_battery_sensor_catalog(
                        self.hass,
                        battery_system=battery_system,
                        profile_id=profile.profile_id,
                        allowed_domains=profile.upstream_domains,
                        config_entry_id=selected_entry_id or None,
                        anchor_entity_id=anchor_entity or None,
                        display_mode="all",
                    )
                    canonical, missing = discover_canonical_entities(
                        catalog,
                        battery_system=battery_system,
                    )
                    if missing:
                        errors["base"] = "battery_integration_missing_telemetry"
                    elif profile.profile_id == "goodwe_ha":
                        inferred_prefix = infer_entity_prefix(canonical)
                        ems_prefix, goodwe_error = await validate_goodwe_ha_profile(
                            self.hass, inferred_prefix
                        )
                        if goodwe_error:
                            errors["base"] = goodwe_error
                        else:
                            user_input[CONF_GOODWE_EMS_ENTITY_PREFIX] = ems_prefix

            if not errors and profile is not None:
                if not profile.requires_upstream:
                    selected_entry_id = ""
                    anchor_entity = ""
                updates: dict[str, Any] = {
                    CONF_BATTERY_CONNECTION_PROFILE: profile.profile_id,
                    CONF_BATTERY_SENSOR_DISPLAY_MODE: user_input.get(
                        CONF_BATTERY_SENSOR_DISPLAY_MODE,
                        BATTERY_SENSOR_DISPLAY_RECOMMENDED,
                    ),
                }
                if battery_system == BATTERY_SYSTEM_SOLPLANET:
                    updates[CONF_SOLPLANET_PROFILE_EXPLICIT] = True
                    if profile.monitoring_only:
                        updates[CONF_MONITORING_MODE] = True
                if selected_entry_id:
                    updates[CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID] = selected_entry_id
                else:
                    updates[CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID] = None
                if anchor_entity:
                    updates[CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY] = anchor_entity
                else:
                    updates[CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY] = None

                if profile.route_value is not None:
                    route_key = {
                        BATTERY_SYSTEM_SUNGROW: CONF_SUNGROW_CONNECTION_TYPE,
                        BATTERY_SYSTEM_FOXESS: CONF_FOXESS_CONNECTION_TYPE,
                        BATTERY_SYSTEM_ALPHAESS: CONF_ALPHAESS_CONNECTION_TYPE,
                        BATTERY_SYSTEM_ANKER_SOLIX: CONF_ANKER_SOLIX_CONNECTION_TYPE,
                    }.get(battery_system)
                    if route_key:
                        updates[route_key] = profile.route_value
                if battery_system == BATTERY_SYSTEM_GOODWE:
                    updates[CONF_CUSTOM_SOLAR_POWER_ENTITY] = str(
                        user_input.get(CONF_CUSTOM_SOLAR_POWER_ENTITY) or ""
                    ).strip()
                if profile.profile_id == "goodwe_ha":
                    updates[CONF_GOODWE_EMS_CONTROL_MODE] = GOODWE_EMS_CONTROL_ENTITY
                    updates[CONF_GOODWE_EMS_ENTITY_PREFIX] = user_input.get(
                        CONF_GOODWE_EMS_ENTITY_PREFIX,
                        "",
                    )
                elif profile.profile_id == "goodwe_direct":
                    # Legacy GoodWe entries can use direct telemetry with an
                    # explicit HA entity relay for EMS commands.  Selecting
                    # the resolved direct profile must not silently replace
                    # that relay with direct EMS control.
                    current_ems_mode = self._get_option(
                        CONF_GOODWE_EMS_CONTROL_MODE,
                        None,
                    )
                    current_ems_prefix = self._get_option(
                        CONF_GOODWE_EMS_ENTITY_PREFIX,
                        "",
                    )
                    if (
                        current_ems_mode == GOODWE_EMS_CONTROL_ENTITY
                        and current_ems_prefix
                    ):
                        updates[CONF_GOODWE_EMS_CONTROL_MODE] = GOODWE_EMS_CONTROL_ENTITY
                        updates[CONF_GOODWE_EMS_ENTITY_PREFIX] = current_ems_prefix
                    else:
                        updates[CONF_GOODWE_EMS_CONTROL_MODE] = GOODWE_EMS_CONTROL_DIRECT

                if profile.profile_id == "sungrow_ihomemanager_native":
                    self._pending_sungrow_profile_updates = updates
                    return await self.async_step_sungrow_connection()
                if profile.profile_id == "solplanet_control":
                    self._pending_solplanet_profile_updates = updates
                    return await self.async_step_solplanet_connection()
                return await self._save_connection_profile_and_reload(updates)

        schema_fields: dict[Any, Any] = {
            vol.Required(
                CONF_BATTERY_CONNECTION_PROFILE,
                default=current_profile.profile_id,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=profile.profile_id, label=profile.label)
                        for profile in profiles
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_BATTERY_SENSOR_DISPLAY_MODE,
                default=self._get_option(
                    CONF_BATTERY_SENSOR_DISPLAY_MODE,
                    BATTERY_SENSOR_DISPLAY_RECOMMENDED,
                ),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=value, label=label)
                        for value, label in BATTERY_SENSOR_DISPLAY_MODES.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        }
        if upstream_entries:
            current_source = self._get_option(
                CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID, ""
            )
            schema_fields[
                vol.Optional(
                    CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID,
                    default=current_source or upstream_entries[0].entry_id,
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(
                            value=source.entry_id,
                            label=f"{source.title or source.entry_id} ({source.domain})",
                        )
                        for source in upstream_entries
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        if battery_system == BATTERY_SYSTEM_SUNGROW:
            # An EntitySelector rejects "" and None, and voluptuous validates an
            # Optional default even when the frontend omits the field.  A blank
            # default therefore made this whole step unsubmittable with
            # "Entity is neither a valid entity ID nor a valid UUID".  Only
            # attach a default once a real entity id is stored; normalizing the
            # stored value also neutralizes the None this step's own save path
            # persists on existing installs.
            stored_anchor = str(
                self._get_option(CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY) or ""
            ).strip()
            anchor_key = (
                vol.Optional(
                    CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY,
                    default=stored_anchor,
                )
                if stored_anchor
                else vol.Optional(CONF_BATTERY_INTEGRATION_ANCHOR_ENTITY)
            )
            schema_fields[anchor_key] = EntitySelector(
                EntitySelectorConfig(domain="sensor")
            )
        if battery_system == BATTERY_SYSTEM_GOODWE:
            schema_fields.update(
                goodwe_site_solar_schema(
                    self._get_option(CONF_CUSTOM_SOLAR_POWER_ENTITY, "")
                )
            )

        return self.async_show_form(
            step_id="battery_connection_profile",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={
                "controls": current_profile.controls_summary,
            },
        )

    async def async_step_custom_battery(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: custom external-controller entities."""
        default_capacity_wh, default_charge_w, default_discharge_w = (
            _default_optimizer_specs_for(BATTERY_SYSTEM_CUSTOM)
        )
        default_capacity_kwh = default_capacity_wh / 1000
        default_charge_kw = default_charge_w / 1000
        default_discharge_kw = default_discharge_w / 1000

        if user_input is not None:
            backup_reserve = (
                user_input.get(
                    CONF_OPTIMIZATION_BACKUP_RESERVE,
                    int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
                )
                / 100.0
            )
            capacity_wh = _form_kwh_to_wh(
                user_input.get(CONF_OPTIMIZATION_BATTERY_CAPACITY_WH),
                default_capacity_kwh,
            )
            charge_w = _form_kw_to_w(
                user_input.get(CONF_OPTIMIZATION_MAX_CHARGE_W),
                default_charge_kw,
            )
            discharge_w = _form_kw_to_w(
                user_input.get(CONF_OPTIMIZATION_MAX_DISCHARGE_W),
                default_discharge_kw,
            )
            max_grid_export_w = _form_optional_kw_to_w(
                user_input.get(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W)
            )
            max_grid_import_w = _form_optional_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W)
                )
            updates = {
                CONF_BATTERY_SYSTEM: BATTERY_SYSTEM_CUSTOM,
                CONF_CUSTOM_BATTERY_LEVEL_ENTITY: user_input[
                    CONF_CUSTOM_BATTERY_LEVEL_ENTITY
                ],
                CONF_CUSTOM_BATTERY_POWER_ENTITY: user_input[
                    CONF_CUSTOM_BATTERY_POWER_ENTITY
                ],
                CONF_CUSTOM_GRID_POWER_ENTITY: user_input[
                    CONF_CUSTOM_GRID_POWER_ENTITY
                ],
                CONF_CUSTOM_SOLAR_POWER_ENTITY: user_input[
                    CONF_CUSTOM_SOLAR_POWER_ENTITY
                ],
                CONF_CUSTOM_LOAD_POWER_ENTITY: user_input[
                    CONF_CUSTOM_LOAD_POWER_ENTITY
                ],
                CONF_OPTIMIZATION_PROVIDER: OPT_PROVIDER_POWERSYNC,
                CONF_OPTIMIZATION_ENABLED: True,
                CONF_MONITORING_MODE: True,
                CONF_OPTIMIZATION_EV_INTEGRATION: False,
                CONF_OPTIMIZATION_COST_FUNCTION: COST_FUNCTION_COST,
                CONF_OPTIMIZATION_BACKUP_RESERVE: backup_reserve,
                CONF_OPTIMIZATION_BATTERY_CAPACITY_WH: capacity_wh,
                CONF_OPTIMIZATION_MAX_CHARGE_W: charge_w,
                CONF_OPTIMIZATION_MAX_DISCHARGE_W: discharge_w,
                CONF_OPTIMIZATION_MAX_GRID_IMPORT_W: max_grid_import_w,
                CONF_OPTIMIZATION_ALLOW_GRID_CHARGE: bool(
                    user_input.get(CONF_OPTIMIZATION_ALLOW_GRID_CHARGE, True)
                ),
                CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED: False,
                CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED: False,
            }
            if max_grid_export_w is not None:
                updates[CONF_OPTIMIZATION_MAX_GRID_EXPORT_W] = max_grid_export_w
            return self._save_connection_and_reload(updates)

        current_capacity_kwh = _stored_wh_to_kwh(
            self._get_option(
                CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                default_capacity_wh,
            ),
            default_capacity_wh,
        )
        current_charge_kw = _stored_w_to_kw(
            self._get_option(CONF_OPTIMIZATION_MAX_CHARGE_W, default_charge_w),
            default_charge_w,
        )
        current_discharge_kw = _stored_w_to_kw(
            self._get_option(
                CONF_OPTIMIZATION_MAX_DISCHARGE_W,
                default_discharge_w,
            ),
            default_discharge_w,
        )
        current_max_grid_export_kw = _stored_optional_w_to_kw(
            self._get_option(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W)
        )
        current_max_grid_import_kw = _stored_optional_w_to_kw(
            self._get_option(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W)
        )
        current_backup_reserve = _stored_ratio_to_percent(
            self._get_option(
                CONF_OPTIMIZATION_BACKUP_RESERVE,
                DEFAULT_OPTIMIZATION_BACKUP_RESERVE,
            ),
            DEFAULT_OPTIMIZATION_BACKUP_RESERVE,
        )

        return self.async_show_form(
            step_id="custom_battery",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_CUSTOM_BATTERY_LEVEL_ENTITY,
                        default=self._get_option(
                            CONF_CUSTOM_BATTERY_LEVEL_ENTITY, ""
                        ),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_CUSTOM_BATTERY_POWER_ENTITY,
                        default=self._get_option(
                            CONF_CUSTOM_BATTERY_POWER_ENTITY, ""
                        ),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_CUSTOM_GRID_POWER_ENTITY,
                        default=self._get_option(CONF_CUSTOM_GRID_POWER_ENTITY, ""),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_CUSTOM_SOLAR_POWER_ENTITY,
                        default=self._get_option(CONF_CUSTOM_SOLAR_POWER_ENTITY, ""),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_CUSTOM_LOAD_POWER_ENTITY,
                        default=self._get_option(CONF_CUSTOM_LOAD_POWER_ENTITY, ""),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Required(
                        CONF_OPTIMIZATION_BACKUP_RESERVE,
                        default=current_backup_reserve,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=100,
                            step=1,
                            unit_of_measurement="%",
                            mode=NumberSelectorMode.SLIDER,
                        )
                    ),
                    vol.Required(
                        CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                        default=current_capacity_kwh,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=200,
                            step=0.1,
                            unit_of_measurement="kWh",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_OPTIMIZATION_MAX_CHARGE_W,
                        default=current_charge_kw,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.1,
                            max=50,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_OPTIMIZATION_MAX_DISCHARGE_W,
                        default=current_discharge_kw,
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.1,
                            max=50,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
                        description=(
                            {"suggested_value": current_max_grid_export_kw}
                            if current_max_grid_export_kw is not None
                            else None
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=100,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
                        description=(
                            {"suggested_value": current_max_grid_import_kw}
                            if current_max_grid_import_kw is not None
                            else None
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=100,
                            step=0.1,
                            unit_of_measurement="kW",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
                        default=self._get_option(
                            CONF_OPTIMIZATION_ALLOW_GRID_CHARGE, True
                        ),
                    ): BooleanSelector(),
                }
            ),
        )

    async def async_step_alphaess_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: AlphaESS Modbus and optional Cloud connection."""
        errors: dict[str, str] = {}

        if user_input is not None:
            connection_type = user_input.get(
                CONF_ALPHAESS_CONNECTION_TYPE,
                self._get_option(
                    CONF_ALPHAESS_CONNECTION_TYPE,
                    ALPHAESS_CONNECTION_MODBUS_CLOUD,
                ),
            )
            host = (user_input.get(CONF_ALPHAESS_MODBUS_HOST) or "").strip()
            port = int(
                user_input.get(
                    CONF_ALPHAESS_MODBUS_PORT,
                    DEFAULT_ALPHAESS_MODBUS_PORT,
                )
            )
            slave_id = int(
                user_input.get(
                    CONF_ALPHAESS_MODBUS_SLAVE_ID,
                    DEFAULT_ALPHAESS_MODBUS_SLAVE_ID,
                )
            )
            export_limit_kw = user_input.get(CONF_ALPHAESS_EXPORT_LIMIT_KW)
            app_id = (user_input.get(CONF_ALPHAESS_CLOUD_APP_ID) or "").strip()
            app_secret = (
                user_input.get(CONF_ALPHAESS_CLOUD_APP_SECRET) or ""
            ).strip()
            serial = (user_input.get(CONF_ALPHAESS_CLOUD_SERIAL) or "").strip()

            if connection_type == ALPHAESS_CONNECTION_MODBUS_CLOUD and not host:
                errors["base"] = "alphaess_host_required"
            elif connection_type == ALPHAESS_CONNECTION_MODBUS_CLOUD:
                from .inverters.alphaess import AlphaESSController

                controller = AlphaESSController(
                    host=host,
                    port=port,
                    slave_id=slave_id,
                    max_export_limit_kw=export_limit_kw,
                )
                try:
                    connected = await controller.connect()
                    if not connected:
                        errors["base"] = "alphaess_connection_failed"
                    else:
                        state = await controller.get_status()
                        if (
                            state.attributes is None
                            or "battery_soc" not in state.attributes
                        ):
                            errors["base"] = "alphaess_no_data"
                finally:
                    try:
                        await controller.disconnect()
                    except Exception:
                        pass

            if (
                not errors
                and connection_type == ALPHAESS_CONNECTION_CLOUD_ONLY
                and (not app_id or not app_secret)
            ):
                errors["base"] = "alphaess_cloud_required"
            elif not errors and (app_id or app_secret):
                if not app_id or not app_secret:
                    errors["base"] = "alphaess_cloud_partial"
                else:
                    from .alphaess_api import AlphaESSCloudClient

                    client = AlphaESSCloudClient(
                        app_id=app_id,
                        app_secret=app_secret,
                        serial=serial,
                    )
                    try:
                        ok, msg = await client.test_connection()
                        if not ok:
                            errors["base"] = "alphaess_cloud_invalid"
                            _LOGGER.warning(
                                "AlphaESS cloud validation failed: %s", msg
                            )
                        else:
                            serial = client.serial
                    finally:
                        try:
                            await client.close()
                        except Exception:
                            pass

            if not errors:
                updates = {
                    CONF_BATTERY_SYSTEM: BATTERY_SYSTEM_ALPHAESS,
                    CONF_ALPHAESS_CONNECTION_TYPE: connection_type,
                    CONF_ALPHAESS_MODBUS_HOST: host,
                    CONF_ALPHAESS_MODBUS_PORT: port,
                    CONF_ALPHAESS_MODBUS_SLAVE_ID: slave_id,
                    CONF_ALPHAESS_DC_CURTAILMENT_ENABLED: user_input.get(
                        CONF_ALPHAESS_DC_CURTAILMENT_ENABLED, False
                    ),
                    CONF_ALPHAESS_CLOUD_ENABLED: bool(app_id and app_secret),
                }
                if export_limit_kw is not None:
                    updates[CONF_ALPHAESS_EXPORT_LIMIT_KW] = float(export_limit_kw)
                if app_id and app_secret:
                    updates[CONF_ALPHAESS_CLOUD_APP_ID] = app_id
                    updates[CONF_ALPHAESS_CLOUD_APP_SECRET] = app_secret
                    updates[CONF_ALPHAESS_CLOUD_SERIAL] = serial
                option_updates = {
                    key: value
                    for key, value in updates.items()
                    if key != CONF_ALPHAESS_CLOUD_APP_SECRET
                }
                return self._save_connection_and_reload(updates, option_updates)

        return self.async_show_form(
            step_id="alphaess_connection",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ALPHAESS_CONNECTION_TYPE,
                        default=self._get_option(
                            CONF_ALPHAESS_CONNECTION_TYPE,
                            ALPHAESS_CONNECTION_MODBUS_CLOUD,
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=ALPHAESS_CONNECTION_MODBUS_CLOUD,
                                    label="Modbus control with optional cloud fallback",
                                ),
                                SelectOptionDict(
                                    value=ALPHAESS_CONNECTION_CLOUD_ONLY,
                                    label="AlphaESS Cloud monitoring only",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_ALPHAESS_MODBUS_HOST,
                        default=self._get_option(CONF_ALPHAESS_MODBUS_HOST, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_ALPHAESS_MODBUS_PORT,
                        default=self._get_option(
                            CONF_ALPHAESS_MODBUS_PORT,
                            DEFAULT_ALPHAESS_MODBUS_PORT,
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    vol.Optional(
                        CONF_ALPHAESS_MODBUS_SLAVE_ID,
                        default=self._get_option(
                            CONF_ALPHAESS_MODBUS_SLAVE_ID,
                            DEFAULT_ALPHAESS_MODBUS_SLAVE_ID,
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=255, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    vol.Optional(
                        CONF_ALPHAESS_EXPORT_LIMIT_KW,
                        description={
                            "suggested_value": self._get_option(
                                CONF_ALPHAESS_EXPORT_LIMIT_KW
                            )
                        },
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.0,
                            max=100.0,
                            step=0.1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="kW",
                        )
                    ),
                    vol.Optional(
                        CONF_ALPHAESS_DC_CURTAILMENT_ENABLED,
                        default=self._get_option(
                            CONF_ALPHAESS_DC_CURTAILMENT_ENABLED, False
                        ),
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_ALPHAESS_CLOUD_APP_ID,
                        default=self._get_option(CONF_ALPHAESS_CLOUD_APP_ID, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_ALPHAESS_CLOUD_APP_SECRET,
                        description={"suggested_value": ""},
                    ): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(
                        CONF_ALPHAESS_CLOUD_SERIAL,
                        default=self._get_option(CONF_ALPHAESS_CLOUD_SERIAL, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                }
            ),
            errors=errors,
        )

    async def async_step_anker_solix(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: Anker Solix direct Modbus or HA integration bridge."""
        errors: dict[str, str] = {}

        if user_input is not None:
            connection_type = user_input.get(
                CONF_ANKER_SOLIX_CONNECTION_TYPE,
                ANKER_SOLIX_CONNECTION_MODBUS,
            )
            capacity_kwh = float(
                user_input.get(
                    CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
                    DEFAULT_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
                )
            )
            max_charge_kw = float(
                user_input.get(
                    CONF_ANKER_SOLIX_MAX_CHARGE_KW,
                    DEFAULT_ANKER_SOLIX_MAX_CHARGE_KW,
                )
            )
            max_discharge_kw = float(
                user_input.get(
                    CONF_ANKER_SOLIX_MAX_DISCHARGE_KW,
                    DEFAULT_ANKER_SOLIX_MAX_DISCHARGE_KW,
                )
            )
            updates = {
                CONF_BATTERY_SYSTEM: BATTERY_SYSTEM_ANKER_SOLIX,
                CONF_ANKER_SOLIX_CONNECTION_TYPE: connection_type,
                CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH: capacity_kwh,
                CONF_ANKER_SOLIX_MAX_CHARGE_KW: max_charge_kw,
                CONF_ANKER_SOLIX_MAX_DISCHARGE_KW: max_discharge_kw,
            }

            try:
                if connection_type == ANKER_SOLIX_CONNECTION_MODBUS:
                    host = (
                        user_input.get(CONF_ANKER_SOLIX_MODBUS_HOST) or ""
                    ).strip()
                    port = int(
                        user_input.get(
                            CONF_ANKER_SOLIX_MODBUS_PORT,
                            DEFAULT_ANKER_SOLIX_MODBUS_PORT,
                        )
                    )
                    slave_id = int(
                        user_input.get(
                            CONF_ANKER_SOLIX_MODBUS_SLAVE_ID,
                            DEFAULT_ANKER_SOLIX_MODBUS_SLAVE_ID,
                        )
                    )
                    if not host:
                        errors["base"] = "anker_solix_host_required"
                    else:
                        from .inverters.anker_solix import AnkerSolixX1ModbusController

                        controller = AnkerSolixX1ModbusController(
                            host=host,
                            port=port,
                            slave_id=slave_id,
                            battery_capacity_kwh=capacity_kwh,
                            max_charge_kw=max_charge_kw,
                            max_discharge_kw=max_discharge_kw,
                        )
                        try:
                            if not await controller.connect():
                                errors["base"] = "cannot_connect"
                        finally:
                            await controller.disconnect()
                        updates.update(
                            {
                                CONF_ANKER_SOLIX_MODBUS_HOST: host,
                                CONF_ANKER_SOLIX_MODBUS_PORT: port,
                                CONF_ANKER_SOLIX_MODBUS_SLAVE_ID: slave_id,
                            }
                        )
                else:
                    domain = (
                        "anker_solix_official"
                        if connection_type == ANKER_SOLIX_CONNECTION_OFFICIAL_HA
                        else "anker_solix"
                    )
                    anker_entries = self.hass.config_entries.async_entries(domain)
                    if not anker_entries:
                        errors["base"] = "anker_solix_ha_not_installed"
                    else:
                        selected_entry_id = self._get_option(
                            CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID,
                            "",
                        )
                        if not selected_entry_id:
                            selected_entry_id = (
                                anker_entries[0].entry_id
                                if len(anker_entries) == 1
                                else user_input.get(
                                    CONF_ANKER_SOLIX_CONFIG_ENTRY_ID,
                                    "",
                                )
                            )
                        entity_prefix = (
                            user_input.get(CONF_ANKER_SOLIX_ENTITY_PREFIX) or ""
                        ).strip()
                        from .inverters.anker_solix import AnkerSolixEntityController

                        controller = AnkerSolixEntityController(
                            self.hass,
                            integration_domain=domain,
                            config_entry_id=selected_entry_id,
                            entity_prefix=entity_prefix,
                            battery_capacity_kwh=capacity_kwh,
                            max_charge_kw=max_charge_kw,
                            max_discharge_kw=max_discharge_kw,
                        )
                        await controller.connect()
                        updates.update(
                            {
                                CONF_ANKER_SOLIX_CONFIG_ENTRY_ID: selected_entry_id,
                                CONF_ANKER_SOLIX_ENTITY_PREFIX: entity_prefix,
                            }
                        )
            except Exception as exc:
                _LOGGER.debug("Anker Solix options validation failed: %s", exc)
                errors["base"] = "cannot_connect"

            if not errors:
                return self._save_connection_and_reload(updates)

        current = {
            key: self._get_option(key)
            for key in (
                CONF_ANKER_SOLIX_CONNECTION_TYPE,
                CONF_ANKER_SOLIX_MODBUS_HOST,
                CONF_ANKER_SOLIX_MODBUS_PORT,
                CONF_ANKER_SOLIX_MODBUS_SLAVE_ID,
                CONF_ANKER_SOLIX_CONFIG_ENTRY_ID,
                CONF_ANKER_SOLIX_ENTITY_PREFIX,
                CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
                CONF_ANKER_SOLIX_MAX_CHARGE_KW,
                CONF_ANKER_SOLIX_MAX_DISCHARGE_KW,
            )
        }
        if user_input is not None:
            current.update(user_input)
        connection_type = current.get(
            CONF_ANKER_SOLIX_CONNECTION_TYPE,
            ANKER_SOLIX_CONNECTION_MODBUS,
        )
        schema_fields: dict[Any, Any] = {
            vol.Required(
                CONF_ANKER_SOLIX_CONNECTION_TYPE,
                default=connection_type,
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in ANKER_SOLIX_CONNECTION_TYPES.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        }

        if connection_type == ANKER_SOLIX_CONNECTION_MODBUS:
            schema_fields[
                vol.Required(
                    CONF_ANKER_SOLIX_MODBUS_HOST,
                    default=current.get(CONF_ANKER_SOLIX_MODBUS_HOST) or "",
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
            schema_fields[
                vol.Required(
                    CONF_ANKER_SOLIX_MODBUS_PORT,
                    default=current.get(CONF_ANKER_SOLIX_MODBUS_PORT)
                    or DEFAULT_ANKER_SOLIX_MODBUS_PORT,
                )
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                )
            )
            schema_fields[
                vol.Required(
                    CONF_ANKER_SOLIX_MODBUS_SLAVE_ID,
                    default=current.get(CONF_ANKER_SOLIX_MODBUS_SLAVE_ID)
                    or DEFAULT_ANKER_SOLIX_MODBUS_SLAVE_ID,
                )
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=1, max=247, step=1, mode=NumberSelectorMode.BOX
                )
            )
        else:
            domain = (
                "anker_solix_official"
                if connection_type == ANKER_SOLIX_CONNECTION_OFFICIAL_HA
                else "anker_solix"
            )
            anker_entries = self.hass.config_entries.async_entries(domain)
            if len(anker_entries) > 1:
                schema_fields[
                    vol.Required(
                        CONF_ANKER_SOLIX_CONFIG_ENTRY_ID,
                        default=current.get(CONF_ANKER_SOLIX_CONFIG_ENTRY_ID)
                        or "",
                    )
                ] = SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=e.entry_id,
                                label=e.title or e.entry_id,
                            )
                            for e in anker_entries
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            schema_fields[
                vol.Optional(
                    CONF_ANKER_SOLIX_ENTITY_PREFIX,
                    default=current.get(CONF_ANKER_SOLIX_ENTITY_PREFIX) or "",
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

        schema_fields[
            vol.Required(
                CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
                default=current.get(CONF_ANKER_SOLIX_BATTERY_CAPACITY_KWH)
                or DEFAULT_ANKER_SOLIX_BATTERY_CAPACITY_KWH,
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=1,
                max=200,
                step=0.1,
                unit_of_measurement="kWh",
                mode=NumberSelectorMode.BOX,
            )
        )
        schema_fields[
            vol.Required(
                CONF_ANKER_SOLIX_MAX_CHARGE_KW,
                default=current.get(CONF_ANKER_SOLIX_MAX_CHARGE_KW)
                or DEFAULT_ANKER_SOLIX_MAX_CHARGE_KW,
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=0.1,
                max=50,
                step=0.1,
                unit_of_measurement="kW",
                mode=NumberSelectorMode.BOX,
            )
        )
        schema_fields[
            vol.Required(
                CONF_ANKER_SOLIX_MAX_DISCHARGE_KW,
                default=current.get(CONF_ANKER_SOLIX_MAX_DISCHARGE_KW)
                or DEFAULT_ANKER_SOLIX_MAX_DISCHARGE_KW,
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=0.1,
                max=50,
                step=0.1,
                unit_of_measurement="kW",
                mode=NumberSelectorMode.BOX,
            )
        )

        return self.async_show_form(
            step_id="anker_solix",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
        )

    async def async_step_auto_update(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: scheduled PowerSync HACS auto-update settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            from .auto_update import normalize_auto_update_time

            try:
                update_time = normalize_auto_update_time(
                    user_input.get(CONF_AUTO_UPDATE_TIME, DEFAULT_AUTO_UPDATE_TIME)
                )
            except (TypeError, ValueError):
                errors[CONF_AUTO_UPDATE_TIME] = "invalid_time"
            else:
                return self._save_and_finish({
                    CONF_AUTO_UPDATE_ENABLED: user_input.get(
                        CONF_AUTO_UPDATE_ENABLED,
                        False,
                    ),
                    CONF_AUTO_UPDATE_TIME: update_time,
                })

        return self.async_show_form(
            step_id="auto_update",
            data_schema=vol.Schema({
                vol.Optional(
                    CONF_AUTO_UPDATE_ENABLED,
                    default=self._get_option(CONF_AUTO_UPDATE_ENABLED, False),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_AUTO_UPDATE_TIME,
                    default=self._get_option(
                        CONF_AUTO_UPDATE_TIME,
                        DEFAULT_AUTO_UPDATE_TIME,
                    ),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            }),
            errors=errors,
        )

    async def async_step_cloud_flow(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: opt-in PowerSync Cloud energy-flow reporter.

        Pushes local grid/solar/battery/load telemetry to PowerSync Cloud
        (ChargeHQ-compatible shape) so accounts without a Tesla energy site
        can still get charge-on-solar decisions. Requires the
        `ha_flow_reporter` beta flag on the account -- the reporter simply
        backs off if it isn't granted yet.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            enabled = bool(user_input.get(CONF_CLOUD_FLOW_REPORT, False))
            grid_entity = user_input.get(CONF_CLOUD_FLOW_GRID_ENTITY, "")
            if enabled and not grid_entity:
                errors[CONF_CLOUD_FLOW_GRID_ENTITY] = "cloud_flow_grid_entity_required"
            else:
                return self._save_and_finish({
                    CONF_CLOUD_FLOW_REPORT: enabled,
                    CONF_CLOUD_FLOW_GRID_ENTITY: grid_entity,
                    CONF_CLOUD_FLOW_SOLAR_ENTITY: user_input.get(
                        CONF_CLOUD_FLOW_SOLAR_ENTITY, ""
                    ),
                    CONF_CLOUD_FLOW_BATTERY_POWER_ENTITY: user_input.get(
                        CONF_CLOUD_FLOW_BATTERY_POWER_ENTITY, ""
                    ),
                    CONF_CLOUD_FLOW_BATTERY_SOC_ENTITY: user_input.get(
                        CONF_CLOUD_FLOW_BATTERY_SOC_ENTITY, ""
                    ),
                    CONF_CLOUD_FLOW_LOAD_ENTITY: user_input.get(
                        CONF_CLOUD_FLOW_LOAD_ENTITY, ""
                    ),
                    CONF_CLOUD_FLOW_INVERT_GRID: bool(
                        user_input.get(CONF_CLOUD_FLOW_INVERT_GRID, False)
                    ),
                })

        current_grid_entity = self._get_option(CONF_CLOUD_FLOW_GRID_ENTITY, "")
        current_solar_entity = self._get_option(CONF_CLOUD_FLOW_SOLAR_ENTITY, "")
        current_battery_power_entity = self._get_option(
            CONF_CLOUD_FLOW_BATTERY_POWER_ENTITY, ""
        )
        current_battery_soc_entity = self._get_option(
            CONF_CLOUD_FLOW_BATTERY_SOC_ENTITY, ""
        )
        current_load_entity = self._get_option(CONF_CLOUD_FLOW_LOAD_ENTITY, "")

        return self.async_show_form(
            step_id="cloud_flow",
            data_schema=vol.Schema({
                vol.Optional(
                    CONF_CLOUD_FLOW_REPORT,
                    default=self._get_option(CONF_CLOUD_FLOW_REPORT, False),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_CLOUD_FLOW_GRID_ENTITY,
                    description=(
                        {"suggested_value": current_grid_entity}
                        if current_grid_entity
                        else None
                    ),
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                vol.Optional(
                    CONF_CLOUD_FLOW_SOLAR_ENTITY,
                    description=(
                        {"suggested_value": current_solar_entity}
                        if current_solar_entity
                        else None
                    ),
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                vol.Optional(
                    CONF_CLOUD_FLOW_BATTERY_POWER_ENTITY,
                    description=(
                        {"suggested_value": current_battery_power_entity}
                        if current_battery_power_entity
                        else None
                    ),
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                vol.Optional(
                    CONF_CLOUD_FLOW_BATTERY_SOC_ENTITY,
                    description=(
                        {"suggested_value": current_battery_soc_entity}
                        if current_battery_soc_entity
                        else None
                    ),
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                vol.Optional(
                    CONF_CLOUD_FLOW_LOAD_ENTITY,
                    description=(
                        {"suggested_value": current_load_entity}
                        if current_load_entity
                        else None
                    ),
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                vol.Optional(
                    CONF_CLOUD_FLOW_INVERT_GRID,
                    default=self._get_option(CONF_CLOUD_FLOW_INVERT_GRID, False),
                ): BooleanSelector(),
            }),
            errors=errors,
        )

    async def async_step_pricing(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: choose or change electricity provider, then configure it."""
        self._from_menu = True

        if user_input is not None:
            provider = user_input.get(CONF_ELECTRICITY_PROVIDER, "amber")
            self._provider = provider

            if provider == "amber":
                return await self.async_step_amber_options()
            if provider == "flow_power":
                return await self.async_step_flow_power_options()
            if provider == "covau":
                return await self.async_step_covau_options()
            if provider in CUSTOM_TOU_PROVIDER_OPTIONS:
                return await self._async_route_custom_tou_options(provider)
            if provider == "localvolts":
                return await self.async_step_localvolts_options()
            if provider == tesla_electric.PROVIDER:
                return await self.async_step_tesla_electric_options()
            if provider == "octopus":
                return await self.async_step_octopus_options()
            if provider == "epex":
                return await self.async_step_epex_options()
            if provider == "nz":
                return await self.async_step_nz_options()
            return await self.async_step_amber_options()

        current_provider = self._get_option(CONF_ELECTRICITY_PROVIDER, "amber")

        return self.async_show_form(
            step_id="pricing",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ELECTRICITY_PROVIDER, default=current_provider
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in ELECTRICITY_PROVIDERS.items()
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    def _covau_options_energy_entity_valid(self, entity_id: str) -> bool:
        if not entity_id:
            return True
        state = self.hass.states.get(entity_id)
        if state is None:
            return False
        attrs = state.attributes or {}
        return (
            str(attrs.get("state_class") or "").lower() == "total_increasing"
            and str(attrs.get("device_class") or "").lower() == "energy"
            and str(attrs.get("unit_of_measurement") or "").lower()
            in {"wh", "kwh", "mwh"}
        )

    async def async_step_covau_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Update an exact CovaU snapshot and its measured settlement meters."""
        errors: dict[str, str] = {}
        current_plan_id = str(self._get_option(CONF_COVAU_PLAN_ID, "") or "")
        current_distributor = str(
            self._get_option(CONF_COVAU_DISTRIBUTOR, "") or ""
        )
        current_snapshot = self._get_option(CONF_COVAU_PLAN_SNAPSHOT, None)
        current_raw = self._get_option(CONF_COVAU_PLAN_RAW, None)
        refresh_key = "covau_refresh_public_plan"

        if user_input is not None:
            plan_id = str(user_input.get(CONF_COVAU_PLAN_ID) or "")
            distributor = str(user_input.get(CONF_COVAU_DISTRIBUTOR) or "")
            import_entity = str(
                user_input.get(CONF_COVAU_IMPORT_ENERGY_ENTITY) or ""
            )
            export_entity = str(
                user_input.get(CONF_COVAU_EXPORT_ENERGY_ENTITY) or ""
            )
            refresh_public_plan = bool(user_input.get(refresh_key, False))
            metadata = SUPPORTED_SOLARMAX_PLANS.get(plan_id)
            keeping_cached_manual = (
                plan_id == current_plan_id
                and isinstance(current_snapshot, dict)
                and bool(current_snapshot.get("manual"))
            )
            keeping_cached_retired = (
                plan_id == current_plan_id
                and plan_id in RETIRED_SOLARMAX_PLAN_IDS
                and isinstance(current_snapshot, dict)
                and current_snapshot.get("plan_id") == plan_id
            )
            keeping_cached_snapshot = keeping_cached_manual or keeping_cached_retired
            if keeping_cached_retired and refresh_public_plan:
                errors[CONF_COVAU_PLAN_ID] = "covau_unsupported_plan"
            elif metadata is None and not keeping_cached_snapshot:
                errors[CONF_COVAU_PLAN_ID] = "covau_unsupported_plan"
            elif metadata is not None and distributor != metadata["distributor"]:
                errors[CONF_COVAU_DISTRIBUTOR] = "covau_distributor_mismatch"
            elif keeping_cached_snapshot and distributor != current_distributor:
                errors[CONF_COVAU_DISTRIBUTOR] = "covau_distributor_mismatch"
            elif import_entity and not self._covau_options_energy_entity_valid(import_entity):
                errors[CONF_COVAU_IMPORT_ENERGY_ENTITY] = "covau_energy_meter_invalid"
            elif export_entity and not self._covau_options_energy_entity_valid(export_entity):
                errors[CONF_COVAU_EXPORT_ENERGY_ENTITY] = "covau_energy_meter_invalid"
            else:
                snapshot_dict = current_snapshot
                raw = current_raw
                if (
                    not keeping_cached_snapshot
                    and (
                        refresh_public_plan
                        or plan_id != current_plan_id
                        or not isinstance(snapshot_dict, dict)
                    )
                ):
                    try:
                        raw = await async_fetch_covau_plan(self.hass, plan_id)
                        snapshot_dict = normalize_covau_plan(
                            raw,
                            plan_id,
                            timezone_token=self.hass.config.time_zone,
                        ).to_dict()
                    except Exception as err:
                        _LOGGER.warning(
                            "CovaU public plan fetch failed for %s: %s", plan_id, err
                        )
                        errors["base"] = "cannot_connect"
                if not errors:
                    return self._save_connection_and_reload({
                        CONF_ELECTRICITY_PROVIDER: "covau",
                        CONF_COVAU_PLAN_ID: plan_id,
                        CONF_COVAU_DISTRIBUTOR: distributor,
                        CONF_COVAU_PLAN_RAW: raw,
                        CONF_COVAU_PLAN_SNAPSHOT: snapshot_dict,
                        CONF_COVAU_IMPORT_ENERGY_ENTITY: import_entity,
                        CONF_COVAU_EXPORT_ENERGY_ENTITY: export_entity,
                    })

        plan_options = [
            SelectOptionDict(
                value=plan_id,
                label=f"{metadata['display_name']} — {metadata['distributor']}",
            )
            for plan_id, metadata in SUPPORTED_SOLARMAX_PLANS.items()
        ]
        if current_plan_id and current_plan_id not in SUPPORTED_SOLARMAX_PLANS:
            plan_options.append(
                SelectOptionDict(
                    value=current_plan_id,
                    label=f"Cached manual plan — {current_plan_id}",
                )
            )
        distributors = sorted(
            {item["distributor"] for item in SUPPORTED_SOLARMAX_PLANS.values()}
            | ({current_distributor} if current_distributor else set())
        )
        return self.async_show_form(
            step_id="covau_options",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_COVAU_PLAN_ID,
                    default=current_plan_id or next(iter(SUPPORTED_SOLARMAX_PLANS)),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=plan_options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    CONF_COVAU_DISTRIBUTOR,
                    default=current_distributor or distributors[0],
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=value, label=value)
                            for value in distributors
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_COVAU_IMPORT_ENERGY_ENTITY,
                    default=self._get_option(CONF_COVAU_IMPORT_ENERGY_ENTITY, ""),
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                vol.Optional(
                    CONF_COVAU_EXPORT_ENERGY_ENTITY,
                    default=self._get_option(CONF_COVAU_EXPORT_ENERGY_ENTITY, ""),
                ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                vol.Required(refresh_key, default=False): BooleanSelector(),
            }),
            errors=errors,
        )

    async def async_step_provider_portal(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: configure provider portal account login."""
        provider = self._get_option(CONF_ELECTRICITY_PROVIDER, "amber")
        if provider == "globird":
            return await self.async_step_globird_portal_options()
        return await self.async_step_init()

    async def async_step_tesla_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: Tesla Energy/EV API provider + local gateway IP."""
        errors: dict[str, str] = {}

        if user_input is not None:
            tesla_provider = user_input.get(
                CONF_TESLA_API_PROVIDER, TESLA_PROVIDER_TESLEMETRY
            )
            ev_choice = user_input.get(
                CONF_TESLA_EV_API_PROVIDER, TESLA_EV_API_PROVIDER_NONE
            )
            # Optional Powerwall local LAN access. Empty gateway IP clears it
            # (back to cloud-only mode); a non-empty IP requires the gateway
            # customer password.
            gateway_ip_raw = user_input.get(CONF_POWERWALL_LOCAL_IP, "")
            try:
                gateway_ip = normalize_powerwall_gateway_host(gateway_ip_raw)
            except ValueError:
                gateway_ip = ""
                errors[CONF_POWERWALL_LOCAL_IP] = "powerwall_gateway_invalid"

            # Validate EV provider
            detected = _detect_tesla_ev_integrations(self.hass)
            if (
                ev_choice == TESLA_EV_API_PROVIDER_FLEET_API
                and not detected["tesla_fleet"]
            ):
                errors[CONF_TESLA_EV_API_PROVIDER] = "tesla_fleet_not_installed"
            elif (
                not errors
                and ev_choice == TESLA_EV_API_PROVIDER_TESLEMETRY
                and not detected["teslemetry"]
                and not self.config_entry.data.get(CONF_TESLA_EV_TELEMETRY_TOKEN)
            ):
                self._pending_init_tesla_input = dict(user_input)
                self._tesla_connection_return = True
                return await self.async_step_options_tesla_ev_token()

            if not errors:
                new_data = dict(self.config_entry.data)
                new_data[CONF_TESLA_API_PROVIDER] = tesla_provider
                new_data[CONF_TESLA_EV_API_PROVIDER] = ev_choice
                # Persist gateway IP changes; remove the key entirely when
                # cleared so the diagnostic binary_sensor flips correctly
                # rather than reading an empty string as "set".
                if gateway_ip:
                    new_data[CONF_POWERWALL_LOCAL_IP] = gateway_ip
                else:
                    new_data.pop(CONF_POWERWALL_LOCAL_IP, None)
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )

                # If user picked PowerSync or Teslemetry, route to token step
                self._tesla_provider = tesla_provider
                if tesla_provider == TESLA_PROVIDER_POWERSYNC:
                    self._tesla_connection_return = True
                    return await self.async_step_powersync_token()
                if tesla_provider == TESLA_PROVIDER_TESLEMETRY:
                    self._tesla_connection_return = True
                    return await self.async_step_teslemetry_token()

                # Fleet API -- save directly
                if not self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID):
                    return await self.async_step_tesla_site()
                self._schedule_entry_reload()
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options)
                )

        current_tesla_provider = self.config_entry.data.get(
            CONF_TESLA_API_PROVIDER, TESLA_PROVIDER_TESLEMETRY
        )
        current_ev_provider = self.config_entry.data.get(
            CONF_TESLA_EV_API_PROVIDER, TESLA_EV_API_PROVIDER_NONE
        )
        current_gateway_ip = self.config_entry.data.get(
            CONF_POWERWALL_LOCAL_IP, ""
        )

        tesla_providers = {
            TESLA_PROVIDER_POWERSYNC: "PowerSync (Free - sign in with Tesla, recommended)",
            TESLA_PROVIDER_FLEET_API: "Tesla Fleet API (Free - requires Tesla Fleet integration)",
            TESLA_PROVIDER_TESLEMETRY: "Teslemetry (~$4/month)",
        }
        tesla_ev_providers = _build_tesla_ev_provider_choices(self.hass)

        return self.async_show_form(
            step_id="tesla_connection",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TESLA_API_PROVIDER,
                        default=current_tesla_provider,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in tesla_providers.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Required(
                        CONF_TESLA_EV_API_PROVIDER,
                        default=current_ev_provider,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in tesla_ev_providers.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    # Optional gateway LAN IP for direct local features.
                    # Pairing is cloud-based; gateway control uses RSA
                    # signing — no password required. Prefill with
                    # suggested_value, not default: the HA frontend omits an
                    # emptied optional field on submit, and a default would
                    # silently restore the old IP so clearing never worked.
                    vol.Optional(
                        CONF_POWERWALL_LOCAL_IP,
                        description={"suggested_value": current_gateway_ip},
                    ): str,
                }
            ),
            errors=errors,
        )

    async def async_step_sigenergy_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: Sigenergy Modbus connection and Cloud credentials."""
        from .sigenergy_api import encode_sigenergy_password

        errors: dict[str, str] = {}

        if user_input is not None:
            modbus_host = user_input.get(CONF_SIGENERGY_MODBUS_HOST, "").strip()
            if not modbus_host:
                errors["base"] = "modbus_host_required"
            else:
                new_data = dict(self.config_entry.data)
                new_data[CONF_SIGENERGY_MODBUS_HOST] = modbus_host
                new_data[CONF_SIGENERGY_MODBUS_PORT] = user_input.get(
                    CONF_SIGENERGY_MODBUS_PORT, DEFAULT_SIGENERGY_MODBUS_PORT
                )
                new_data[CONF_SIGENERGY_MODBUS_SLAVE_ID] = user_input.get(
                    CONF_SIGENERGY_MODBUS_SLAVE_ID, DEFAULT_SIGENERGY_MODBUS_SLAVE_ID
                )
                new_data[CONF_SIGENERGY_DC_CURTAILMENT_ENABLED] = user_input.get(
                    CONF_SIGENERGY_DC_CURTAILMENT_ENABLED, False
                )
                export_limit = user_input.get(CONF_SIGENERGY_EXPORT_LIMIT_KW)
                if export_limit is not None:
                    new_data[CONF_SIGENERGY_EXPORT_LIMIT_KW] = export_limit
                elif CONF_SIGENERGY_EXPORT_LIMIT_KW in new_data:
                    del new_data[CONF_SIGENERGY_EXPORT_LIMIT_KW]

                # Cloud credentials
                sigen_username = user_input.get(CONF_SIGENERGY_USERNAME, "").strip()
                sigen_password = user_input.get(CONF_SIGENERGY_PASSWORD, "").strip()
                sigen_pass_enc = user_input.get(CONF_SIGENERGY_PASS_ENC, "").strip()
                sigen_device_id = user_input.get(CONF_SIGENERGY_DEVICE_ID, "").strip()
                sigen_cloud_region = user_input.get(
                    CONF_SIGENERGY_CLOUD_REGION,
                    DEFAULT_SIGENERGY_CLOUD_REGION,
                )
                sigen_station_id = user_input.get(CONF_SIGENERGY_STATION_ID, "").strip()

                if sigen_pass_enc:
                    final_pass_enc = sigen_pass_enc
                elif sigen_password:
                    final_pass_enc = encode_sigenergy_password(sigen_password)
                else:
                    final_pass_enc = ""

                if sigen_username:
                    new_data[CONF_SIGENERGY_USERNAME] = sigen_username
                if final_pass_enc:
                    new_data[CONF_SIGENERGY_PASS_ENC] = final_pass_enc
                if sigen_device_id:
                    new_data[CONF_SIGENERGY_DEVICE_ID] = sigen_device_id
                previous_cloud_region = new_data.get(
                    CONF_SIGENERGY_CLOUD_REGION,
                    DEFAULT_SIGENERGY_CLOUD_REGION,
                )
                new_data[CONF_SIGENERGY_CLOUD_REGION] = sigen_cloud_region
                if previous_cloud_region != sigen_cloud_region:
                    new_data.pop(CONF_SIGENERGY_ACCESS_TOKEN, None)
                    new_data.pop(CONF_SIGENERGY_REFRESH_TOKEN, None)
                    new_data.pop(CONF_SIGENERGY_TOKEN_EXPIRES_AT, None)
                if sigen_station_id:
                    previous_station_id = new_data.get(CONF_SIGENERGY_STATION_ID)
                    new_data[CONF_SIGENERGY_STATION_ID] = sigen_station_id
                    if previous_station_id != sigen_station_id:
                        new_data.pop(CONF_SIGENERGY_TARIFF_STATION_ID, None)
                        new_data.pop(CONF_SIGENERGY_TARIFF_STATION_SOURCE_ID, None)

                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )
                self._schedule_entry_reload()
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options)
                )

        current_modbus_host = self._get_option(CONF_SIGENERGY_MODBUS_HOST, "")
        current_modbus_port = self._get_option(
            CONF_SIGENERGY_MODBUS_PORT, DEFAULT_SIGENERGY_MODBUS_PORT
        )
        current_modbus_slave_id = self._get_option(
            CONF_SIGENERGY_MODBUS_SLAVE_ID, DEFAULT_SIGENERGY_MODBUS_SLAVE_ID
        )
        current_dc_curtailment = self._get_option(
            CONF_SIGENERGY_DC_CURTAILMENT_ENABLED, False
        )
        current_export_limit = self.config_entry.data.get(
            CONF_SIGENERGY_EXPORT_LIMIT_KW
        )
        current_sigen_username = self.config_entry.data.get(CONF_SIGENERGY_USERNAME, "")
        current_sigen_device_id = self.config_entry.data.get(
            CONF_SIGENERGY_DEVICE_ID, ""
        )
        current_sigen_cloud_region = self.config_entry.data.get(
            CONF_SIGENERGY_CLOUD_REGION, DEFAULT_SIGENERGY_CLOUD_REGION
        )
        current_sigen_station_id = self.config_entry.data.get(
            CONF_SIGENERGY_STATION_ID, ""
        )

        return self.async_show_form(
            step_id="sigenergy_connection",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SIGENERGY_MODBUS_HOST,
                        default=current_modbus_host,
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SIGENERGY_MODBUS_PORT,
                        default=current_modbus_port,
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_SIGENERGY_MODBUS_SLAVE_ID,
                        default=current_modbus_slave_id,
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=247, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_SIGENERGY_DC_CURTAILMENT_ENABLED,
                        default=current_dc_curtailment,
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_SIGENERGY_EXPORT_LIMIT_KW,
                        description={"suggested_value": current_export_limit},
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=100, step=0.1, unit_of_measurement="kW",
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_SIGENERGY_USERNAME,
                        default=current_sigen_username,
                        description={"suggested_value": current_sigen_username},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SIGENERGY_PASSWORD,
                        description={"suggested_value": ""},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                    vol.Optional(
                        CONF_SIGENERGY_PASS_ENC,
                        description={"suggested_value": ""},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                    vol.Optional(
                        CONF_SIGENERGY_DEVICE_ID,
                        default=current_sigen_device_id,
                        description={"suggested_value": current_sigen_device_id},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Required(
                        CONF_SIGENERGY_CLOUD_REGION,
                        default=current_sigen_cloud_region,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in SIGENERGY_CLOUD_REGIONS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_SIGENERGY_STATION_ID,
                        default=current_sigen_station_id,
                        description={"suggested_value": current_sigen_station_id},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                }
            ),
            errors=errors,
        )

    async def async_step_sungrow_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: Sungrow Modbus connection settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            connection_type = user_input.get(
                CONF_SUNGROW_CONNECTION_TYPE,
                SUNGROW_CONNECTION_DIRECT,
            )
            modbus_host = user_input.get(CONF_SUNGROW_HOST, "").strip()
            default_port = (
                DEFAULT_SUNGROW_IHOMEMANAGER_PORT
                if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER
                else DEFAULT_SUNGROW_PORT
            )
            sungrow_port = user_input.get(CONF_SUNGROW_PORT, default_port)
            sungrow_slave_id = user_input.get(
                CONF_SUNGROW_SLAVE_ID,
                DEFAULT_SUNGROW_SLAVE_ID,
            )
            native_settings = {}
            if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE:
                native_values = {**self.config_entry.data, **self.config_entry.options, **user_input}
                native_error = await validate_sungrow_native_connection(self.hass, native_values)
                if native_error:
                    errors["base"] = native_error
                else:
                    from .sungrow_ihomemanager_config import native_connection_settings
                    native_settings = native_connection_settings(native_values)

            if not modbus_host:
                errors["base"] = "sungrow_host_required"
            elif (
                connection_type == SUNGROW_CONNECTION_IHOMEMANAGER
                and int(sungrow_port) not in (503, 504)
            ):
                errors["base"] = "sungrow_ihomemanager_plaintext_port_required"
            elif self._sungrow_ac_inverter_conflicts(
                modbus_host,
                sungrow_port,
                sungrow_slave_id,
            ):
                errors["base"] = "sungrow_modbus_conflict"
            elif not errors:
                new_data = dict(self.config_entry.data)
                new_options = dict(self.config_entry.options)
                new_data.update(getattr(self, "_pending_sungrow_profile_updates", {}))
                new_options.update(getattr(self, "_pending_sungrow_profile_updates", {}))
                new_data.update(native_settings)
                new_options.update(native_settings)
                profile_id = {SUNGROW_CONNECTION_DIRECT: "sungrow_direct",
                              SUNGROW_CONNECTION_IHOMEMANAGER: "sungrow_ihomemanager",
                              SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE: "sungrow_ihomemanager_native"}[connection_type]
                new_data[CONF_BATTERY_CONNECTION_PROFILE] = profile_id
                new_options[CONF_BATTERY_CONNECTION_PROFILE] = profile_id
                if (connection_type == SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE
                        and self._get_option(CONF_SUNGROW_CONNECTION_TYPE) != connection_type):
                    new_data[CONF_MONITORING_MODE] = True
                    new_options[CONF_MONITORING_MODE] = True
                new_data[CONF_SUNGROW_CONNECTION_TYPE] = connection_type
                new_data[CONF_SUNGROW_HOST] = modbus_host
                new_data[CONF_SUNGROW_PORT] = sungrow_port
                new_data[CONF_SUNGROW_SLAVE_ID] = sungrow_slave_id
                new_options[CONF_SUNGROW_CONNECTION_TYPE] = connection_type
                new_options[CONF_SUNGROW_HOST] = modbus_host
                new_options[CONF_SUNGROW_PORT] = sungrow_port
                new_options[CONF_SUNGROW_SLAVE_ID] = sungrow_slave_id
                if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER:
                    new_data[CONF_MONITORING_MODE] = True
                    new_options[CONF_MONITORING_MODE] = True
                self._remove_legacy_sungrow_dual_options(new_data, new_options)

                monitoring_handoff = (
                    (connection_type in (SUNGROW_CONNECTION_IHOMEMANAGER, SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE)
                     or self._get_option(CONF_SUNGROW_CONNECTION_TYPE) == SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE)
                    and not bool(
                        self._get_option(
                            CONF_MONITORING_MODE,
                            self.config_entry.data.get(
                                CONF_MONITORING_MODE,
                                False,
                            ),
                        )
                    )
                )
                if monitoring_handoff:
                    try:
                        await async_prepare_monitoring_handoff(
                            self.hass,
                            self.config_entry,
                        )
                    except Exception as err:
                        finish_monitoring_handoff(self.hass, self.config_entry)
                        _LOGGER.warning(
                            "Sungrow iHomeManager telemetry-only mode was not "
                            "enabled because control cleanup failed: %s",
                            err,
                        )
                        return self.async_abort(
                            reason="monitoring_cleanup_failed"
                        )
                try:
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data=new_data,
                        options=new_options,
                    )
                finally:
                    if monitoring_handoff:
                        finish_monitoring_handoff(
                            self.hass,
                            self.config_entry,
                        )
                self._schedule_entry_reload()
                return self.async_create_entry(title="", data=new_options)

        current_connection_type = getattr(self, "_pending_sungrow_profile_updates", {}).get(
            CONF_SUNGROW_CONNECTION_TYPE,
            self._get_option(CONF_SUNGROW_CONNECTION_TYPE, SUNGROW_CONNECTION_DIRECT),
        )
        current_host = self._get_option(CONF_SUNGROW_HOST, "")
        current_port = self._get_option(
            CONF_SUNGROW_PORT,
            (
                DEFAULT_SUNGROW_IHOMEMANAGER_PORT
                if current_connection_type == SUNGROW_CONNECTION_IHOMEMANAGER
                else DEFAULT_SUNGROW_PORT
            ),
        )
        current_slave_id = self._get_option(
            CONF_SUNGROW_SLAVE_ID, DEFAULT_SUNGROW_SLAVE_ID
        )

        return self.async_show_form(
            step_id="sungrow_connection",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SUNGROW_CONNECTION_TYPE,
                        default=current_connection_type,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=key, label=label)
                                for key, label in SUNGROW_CONNECTION_TYPES.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_SUNGROW_HOST,
                        default=current_host,
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SUNGROW_PORT,
                        default=current_port,
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_SUNGROW_SLAVE_ID,
                        default=current_slave_id,
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=247, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    **sungrow_native_schema({**self.config_entry.data, **self.config_entry.options}),
                }
            ),
            errors=errors,
        )

    async def async_step_history_relink(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: relink mkaiser Sungrow history to PowerSync entities."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if user_input.get("confirm") is not True:
                errors["base"] = "confirm_required"
            else:
                result = apply_history_relink(self.hass, self.config_entry)
                if result.get("applied_count", 0) > 0:
                    return self.async_create_entry(
                        title="",
                        data=dict(self.config_entry.options),
                    )
                errors["base"] = "no_ready_history_relinks"

        preview = preview_history_relink(self.hass, self.config_entry)
        return self.async_show_form(
            step_id="history_relink",
            data_schema=vol.Schema(
                {
                    vol.Required("confirm", default=False): BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={
                "summary": format_history_relink_summary(preview),
            },
        )

    async def async_step_foxess_connection_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: FoxESS Modbus connection settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            conn_type = user_input.get(
                CONF_FOXESS_CONNECTION_TYPE, FOXESS_CONNECTION_TCP
            )
            modbus_host = user_input.get(CONF_FOXESS_HOST, "").strip()
            serial_port = user_input.get(CONF_FOXESS_SERIAL_PORT, "").strip()
            cloud_api_key = user_input.get(CONF_FOXESS_CLOUD_API_KEY, "").strip()
            cloud_device_sn = user_input.get(CONF_FOXESS_CLOUD_DEVICE_SN, "").strip()
            entity_entry_id = user_input.get(CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID, "").strip()
            entity_prefix = user_input.get(CONF_FOXESS_ENTITY_PREFIX, "").strip()
            entity_entries = _foxess_modbus_entry_options(self.hass)
            if conn_type == FOXESS_CONNECTION_ENTITY and not entity_entry_id and len(entity_entries) == 1:
                entity_entry_id = entity_entries[0]["value"]

            if conn_type == FOXESS_CONNECTION_TCP and not modbus_host:
                errors["base"] = "foxess_host_required"
            elif conn_type == FOXESS_CONNECTION_SERIAL and not serial_port:
                errors["base"] = "foxess_serial_required"
            elif conn_type == FOXESS_CONNECTION_CLOUD and (not cloud_api_key or not cloud_device_sn):
                errors["base"] = "foxess_cloud_required"
            elif conn_type == FOXESS_CONNECTION_ENTITY:
                valid, error = await _validate_foxess_entity_bridge(
                    self.hass,
                    entity_entry_id,
                    entity_prefix,
                )
                if not valid:
                    errors["base"] = error or "foxess_entity_connect_failed"
            if not errors:
                new_data = dict(self.config_entry.data)
                new_data[CONF_FOXESS_CONNECTION_TYPE] = conn_type
                if conn_type == FOXESS_CONNECTION_TCP:
                    new_data[CONF_FOXESS_HOST] = modbus_host
                    new_data[CONF_FOXESS_PORT] = user_input.get(
                        CONF_FOXESS_PORT, DEFAULT_FOXESS_PORT
                    )
                elif conn_type == FOXESS_CONNECTION_SERIAL:
                    new_data[CONF_FOXESS_SERIAL_PORT] = serial_port
                    new_data[CONF_FOXESS_SERIAL_BAUDRATE] = user_input.get(
                        CONF_FOXESS_SERIAL_BAUDRATE, DEFAULT_FOXESS_SERIAL_BAUDRATE
                    )
                elif conn_type == FOXESS_CONNECTION_ENTITY:
                    if entity_entry_id:
                        new_data[CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID] = entity_entry_id
                    else:
                        new_data.pop(CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID, None)
                    if entity_prefix:
                        new_data[CONF_FOXESS_ENTITY_PREFIX] = entity_prefix
                    else:
                        new_data.pop(CONF_FOXESS_ENTITY_PREFIX, None)
                else:
                    new_data[CONF_FOXESS_CLOUD_API_KEY] = cloud_api_key
                    new_data[CONF_FOXESS_CLOUD_DEVICE_SN] = cloud_device_sn
                new_data[CONF_FOXESS_SLAVE_ID] = user_input.get(
                    CONF_FOXESS_SLAVE_ID, DEFAULT_FOXESS_SLAVE_ID
                )

                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )
                self._schedule_entry_reload()
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options)
                )

        current_conn_type = self._get_option(
            CONF_FOXESS_CONNECTION_TYPE, FOXESS_CONNECTION_TCP
        )
        current_host = self._get_option(CONF_FOXESS_HOST, "")
        current_port = self._get_option(CONF_FOXESS_PORT, DEFAULT_FOXESS_PORT)
        current_slave_id = self._get_option(
            CONF_FOXESS_SLAVE_ID, DEFAULT_FOXESS_SLAVE_ID
        )
        current_serial_port = self._get_option(CONF_FOXESS_SERIAL_PORT, "")
        current_baudrate = self._get_option(
            CONF_FOXESS_SERIAL_BAUDRATE, DEFAULT_FOXESS_SERIAL_BAUDRATE
        )
        current_cloud_api_key = self._get_option(CONF_FOXESS_CLOUD_API_KEY, "")
        current_cloud_device_sn = self._get_option(CONF_FOXESS_CLOUD_DEVICE_SN, "")
        current_entity_entry_id = self._get_option(CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID, "")
        current_entity_prefix = self._get_option(CONF_FOXESS_ENTITY_PREFIX, "")

        foxess_conn_types = {
            FOXESS_CONNECTION_TCP: "Modbus TCP",
            FOXESS_CONNECTION_SERIAL: "RS485 Serial",
            FOXESS_CONNECTION_CLOUD: "FoxESS Cloud API",
            FOXESS_CONNECTION_ENTITY: "Entity bridge (foxess_modbus)",
        }
        schema_fields: dict[Any, Any] = {
            vol.Required(
                CONF_FOXESS_CONNECTION_TYPE,
                default=current_conn_type,
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in foxess_conn_types.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                CONF_FOXESS_HOST,
                default=current_host,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_FOXESS_PORT,
                default=current_port,
            ): NumberSelector(NumberSelectorConfig(
                min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_FOXESS_SLAVE_ID,
                default=current_slave_id,
            ): NumberSelector(NumberSelectorConfig(
                min=1, max=247, step=1, mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_FOXESS_SERIAL_PORT,
                default=current_serial_port,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_FOXESS_SERIAL_BAUDRATE,
                default=current_baudrate,
            ): NumberSelector(NumberSelectorConfig(
                min=300, max=115200, step=1, mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_FOXESS_CLOUD_API_KEY,
                default=current_cloud_api_key,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Optional(
                CONF_FOXESS_CLOUD_DEVICE_SN,
                default=current_cloud_device_sn,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
        }
        entity_entry_options = _foxess_modbus_entry_options(self.hass)
        if entity_entry_options:
            schema_fields[
                vol.Optional(
                    CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID,
                    default=current_entity_entry_id or entity_entry_options[0]["value"],
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=entity_entry_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        schema_fields[
            vol.Optional(CONF_FOXESS_ENTITY_PREFIX, default=current_entity_prefix)
        ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

        return self.async_show_form(
            step_id="foxess_connection_options",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
        )

    async def async_step_goodwe_connection_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: GoodWe connection settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            goodwe_host = (user_input.get(CONF_GOODWE_HOST) or "").strip()
            requested_control = resolve_goodwe_ems_control_mode_for_protocol(
                self.hass,
                user_input.get(CONF_GOODWE_EMS_CONTROL_MODE),
                user_input.get(CONF_GOODWE_EMS_ENTITY_PREFIX, "").strip(),
                user_input.get(CONF_GOODWE_PROTOCOL, "udp"),
            )
            if not goodwe_host and requested_control != GOODWE_EMS_CONTROL_ENTITY:
                errors["base"] = "goodwe_connect_failed"
            else:
                ems_prefix = user_input.get(CONF_GOODWE_EMS_ENTITY_PREFIX, "").strip()
                protocol = user_input.get(CONF_GOODWE_PROTOCOL, "udp")
                ems_control_mode = resolve_goodwe_ems_control_mode_for_protocol(
                    self.hass,
                    user_input.get(CONF_GOODWE_EMS_CONTROL_MODE),
                    ems_prefix,
                    protocol,
                )
                resolved_ems_prefix = (
                    resolve_goodwe_ems_entity_prefix(self.hass, ems_prefix)
                    if ems_control_mode == GOODWE_EMS_CONTROL_ENTITY
                    else ems_prefix
                )
                ems_error = validate_goodwe_ems_control_mode(
                    self.hass,
                    ems_control_mode,
                    resolved_ems_prefix,
                )
                if ems_error:
                    errors["base"] = ems_error
                else:
                    new_data = dict(self.config_entry.data)
                    new_options = dict(self.config_entry.options)
                    port = resolve_goodwe_port(
                        protocol, user_input.get(CONF_GOODWE_PORT)
                    )
                    curtailment_method = user_input.get(
                        CONF_GOODWE_CURTAILMENT_METHOD,
                        GOODWE_CURTAILMENT_EXPORT_LIMIT,
                    )
                    if curtailment_method not in (
                        GOODWE_CURTAILMENT_EXPORT_LIMIT,
                        GOODWE_CURTAILMENT_EMS_LOAD_FOLLOWING,
                    ):
                        curtailment_method = GOODWE_CURTAILMENT_EXPORT_LIMIT
                    goodwe_values = {
                        CONF_GOODWE_HOST: goodwe_host,
                        CONF_GOODWE_PORT: port,
                        CONF_GOODWE_PROTOCOL: protocol,
                        CONF_GOODWE_EMS_CONTROL_MODE: ems_control_mode,
                        CONF_GOODWE_CURTAILMENT_METHOD: curtailment_method,
                        CONF_GOODWE_NEGATIVE_IMPORT_ENABLED: bool(
                            user_input.get(CONF_GOODWE_NEGATIVE_IMPORT_ENABLED, False)
                        ),
                    }
                    new_data.update(goodwe_values)
                    new_options.update(goodwe_values)
                    site_solar = str(
                        user_input.get(CONF_CUSTOM_SOLAR_POWER_ENTITY) or ""
                    ).strip()
                    for target in (new_data, new_options):
                        if site_solar:
                            target[CONF_CUSTOM_SOLAR_POWER_ENTITY] = site_solar
                        else:
                            target.pop(CONF_CUSTOM_SOLAR_POWER_ENTITY, None)
                    if ems_control_mode == GOODWE_EMS_CONTROL_ENTITY:
                        new_data[CONF_GOODWE_EMS_ENTITY_PREFIX] = resolved_ems_prefix
                        new_options[CONF_GOODWE_EMS_ENTITY_PREFIX] = resolved_ems_prefix
                    else:
                        new_data.pop(CONF_GOODWE_EMS_ENTITY_PREFIX, None)
                        new_options.pop(CONF_GOODWE_EMS_ENTITY_PREFIX, None)

                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=new_data
                    )
                    self._schedule_entry_reload()
                    return self.async_create_entry(
                        title="", data=new_options
                    )

        current_host = self._get_option(CONF_GOODWE_HOST, "")
        current_protocol = self._get_option(CONF_GOODWE_PROTOCOL, "udp")
        current_port = resolve_goodwe_port(
            current_protocol,
            self._get_option(CONF_GOODWE_PORT, DEFAULT_GOODWE_PORT_UDP),
        )
        current_ems_prefix = self._get_option(CONF_GOODWE_EMS_ENTITY_PREFIX, "")
        current_ems_control_mode = resolve_goodwe_ems_control_mode(
            self._get_option(CONF_GOODWE_EMS_CONTROL_MODE, None),
            current_ems_prefix,
        )

        goodwe_protocols = {
            "udp": "UDP direct control (port 8899)",
            "tcp": "TCP / LAN Kit-20 (port 502)",
        }

        return self.async_show_form(
            step_id="goodwe_connection_options",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_GOODWE_HOST,
                        default=current_host or "",
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Required(
                        CONF_GOODWE_PROTOCOL,
                        default=current_protocol,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in goodwe_protocols.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_GOODWE_PORT,
                        default=current_port,
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_GOODWE_EMS_CONTROL_MODE,
                        default=current_ems_control_mode,
                    ): SelectSelector(SelectSelectorConfig(
                        options=goodwe_ems_control_options(),
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_GOODWE_EMS_ENTITY_PREFIX,
                        default=current_ems_prefix or "goodwe",
                        description={
                            "suggested_value": current_ems_prefix or "goodwe"
                        },
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Required(
                        CONF_GOODWE_CURTAILMENT_METHOD,
                        default=self._get_option(
                            CONF_GOODWE_CURTAILMENT_METHOD,
                            GOODWE_CURTAILMENT_EXPORT_LIMIT,
                        ),
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=GOODWE_CURTAILMENT_EXPORT_LIMIT,
                                label="Export limit 0 W (default)",
                            ),
                            SelectOptionDict(
                                value=GOODWE_CURTAILMENT_EMS_LOAD_FOLLOWING,
                                label="EMS load following (BuyPower 0 W)",
                            ),
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_GOODWE_NEGATIVE_IMPORT_ENABLED,
                        default=bool(
                            self._get_option(CONF_GOODWE_NEGATIVE_IMPORT_ENABLED, False)
                        ),
                    ): BooleanSelector(),
                    **goodwe_site_solar_schema(
                        self._get_option(CONF_CUSTOM_SOLAR_POWER_ENTITY, "")
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_esy_sunhome_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: re-select the upstream esy_sunhome integration entry."""
        esy_entries = self.hass.config_entries.async_entries("esy_sunhome")
        if not esy_entries:
            return self.async_abort(reason="esy_sunhome_not_installed")

        errors: dict[str, str] = {}

        if user_input is not None:
            selected_entry_id = user_input.get(CONF_ESY_CONFIG_ENTRY_ID, "")
            esy_entry = self.hass.config_entries.async_get_entry(selected_entry_id)
            if not esy_entry or not esy_entry.data.get("device_id"):
                errors["base"] = "esy_sunhome_no_device"
            else:
                new_data = dict(self.config_entry.data)
                new_data[CONF_ESY_CONFIG_ENTRY_ID] = selected_entry_id
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )
                self._schedule_entry_reload()
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options)
                )

        current_entry_id = self._get_option(
            CONF_ESY_CONFIG_ENTRY_ID,
            self.config_entry.data.get(CONF_ESY_CONFIG_ENTRY_ID, ""),
        )
        entry_options = {e.entry_id: e.title or e.entry_id for e in esy_entries}

        return self.async_show_form(
            step_id="esy_sunhome_connection",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_ESY_CONFIG_ENTRY_ID,
                    default=current_entry_id,
                ): SelectSelector(SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in entry_options.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )),
            }),
            errors=errors,
        )

    async def async_step_solax_battery_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: Solax connection settings."""
        from .inverters.solax_battery import SolaxBatteryController

        solax_entries = self.hass.config_entries.async_entries("solax_modbus")
        if not solax_entries:
            return self.async_abort(reason="solax_not_installed")

        errors: dict[str, str] = {}
        description_placeholders: dict[str, str] = {}

        if user_input is not None:
            if len(solax_entries) == 1:
                selected_entry_id = solax_entries[0].entry_id
            else:
                selected_entry_id = user_input.get(CONF_SOLAX_CONFIG_ENTRY_ID, "")
            entity_prefix = (user_input.get(CONF_SOLAX_ENTITY_PREFIX) or "").strip()
            try:
                ctrl = SolaxBatteryController(
                    self.hass,
                    entity_prefix=entity_prefix,
                    solax_entry_id=selected_entry_id,
                    battery_nominal_v=float(user_input.get(CONF_SOLAX_BATTERY_NOMINAL_V, DEFAULT_SOLAX_BATTERY_NOMINAL_V)),
                    max_charge_current_a=float(user_input.get(CONF_SOLAX_MAX_CHARGE_CURRENT_A, DEFAULT_SOLAX_MAX_CHARGE_CURRENT_A)),
                    max_discharge_current_a=float(user_input.get(CONF_SOLAX_MAX_DISCHARGE_CURRENT_A, DEFAULT_SOLAX_MAX_DISCHARGE_CURRENT_A)),
                )
                await ctrl.connect()
                new_data = dict(self.config_entry.data)
                new_data[CONF_SOLAX_CONFIG_ENTRY_ID] = selected_entry_id
                if entity_prefix:
                    new_data[CONF_SOLAX_ENTITY_PREFIX] = entity_prefix
                elif CONF_SOLAX_ENTITY_PREFIX in new_data:
                    del new_data[CONF_SOLAX_ENTITY_PREFIX]
                new_data[CONF_SOLAX_BATTERY_CAPACITY_KWH] = float(user_input.get(CONF_SOLAX_BATTERY_CAPACITY_KWH, DEFAULT_SOLAX_BATTERY_CAPACITY_KWH))
                new_data[CONF_SOLAX_BATTERY_NOMINAL_V] = float(user_input.get(CONF_SOLAX_BATTERY_NOMINAL_V, DEFAULT_SOLAX_BATTERY_NOMINAL_V))
                new_data[CONF_SOLAX_MAX_CHARGE_CURRENT_A] = float(user_input.get(CONF_SOLAX_MAX_CHARGE_CURRENT_A, DEFAULT_SOLAX_MAX_CHARGE_CURRENT_A))
                new_data[CONF_SOLAX_MAX_DISCHARGE_CURRENT_A] = float(user_input.get(CONF_SOLAX_MAX_DISCHARGE_CURRENT_A, DEFAULT_SOLAX_MAX_DISCHARGE_CURRENT_A))
                self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
                self._schedule_entry_reload()
                return self.async_create_entry(title="", data=dict(self.config_entry.options))
            except ValueError as exc:
                msg = str(exc)
                if "solax_missing_entities:" in msg:
                    missing_list = msg.split(":", 1)[1]
                    _LOGGER.warning("Solax options: missing entities: %s", missing_list)
                    errors["base"] = "solax_missing_entities"
                    first_missing = missing_list.split(",")[0].strip()
                    description_placeholders["first_missing"] = first_missing
                else:
                    errors["base"] = "solax_connect_failed"
            except Exception as exc:
                _LOGGER.error("Solax options error: %s", exc)
                errors["base"] = "solax_connect_failed"

        current_entry_id = self._get_option(
            CONF_SOLAX_CONFIG_ENTRY_ID,
            self.config_entry.data.get(CONF_SOLAX_CONFIG_ENTRY_ID, ""),
        )
        current_capacity = self._get_option(CONF_SOLAX_BATTERY_CAPACITY_KWH, self.config_entry.data.get(CONF_SOLAX_BATTERY_CAPACITY_KWH, DEFAULT_SOLAX_BATTERY_CAPACITY_KWH))
        current_nominal_v = self._get_option(CONF_SOLAX_BATTERY_NOMINAL_V, self.config_entry.data.get(CONF_SOLAX_BATTERY_NOMINAL_V, DEFAULT_SOLAX_BATTERY_NOMINAL_V))
        current_charge_a = self._get_option(CONF_SOLAX_MAX_CHARGE_CURRENT_A, self.config_entry.data.get(CONF_SOLAX_MAX_CHARGE_CURRENT_A, DEFAULT_SOLAX_MAX_CHARGE_CURRENT_A))
        current_discharge_a = self._get_option(CONF_SOLAX_MAX_DISCHARGE_CURRENT_A, self.config_entry.data.get(CONF_SOLAX_MAX_DISCHARGE_CURRENT_A, DEFAULT_SOLAX_MAX_DISCHARGE_CURRENT_A))
        current_entity_prefix = self._get_option(
            CONF_SOLAX_ENTITY_PREFIX,
            self.config_entry.data.get(CONF_SOLAX_ENTITY_PREFIX, ""),
        )

        entry_options = {e.entry_id: e.title or e.entry_id for e in solax_entries}
        if not current_entry_id and entry_options:
            current_entry_id = next(iter(entry_options))

        return self.async_show_form(
            step_id="solax_battery_options",
            data_schema=vol.Schema({
                vol.Required(CONF_SOLAX_CONFIG_ENTRY_ID, default=current_entry_id): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in entry_options.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_SOLAX_BATTERY_CAPACITY_KWH, default=current_capacity): NumberSelector(
                    NumberSelectorConfig(min=1, max=100, step=0.1, mode=NumberSelectorMode.BOX, unit_of_measurement="kWh")
                ),
                vol.Required(CONF_SOLAX_BATTERY_NOMINAL_V, default=current_nominal_v): NumberSelector(
                    NumberSelectorConfig(min=24, max=500, step=0.1, mode=NumberSelectorMode.BOX, unit_of_measurement="V")
                ),
                vol.Required(CONF_SOLAX_MAX_CHARGE_CURRENT_A, default=current_charge_a): NumberSelector(
                    NumberSelectorConfig(min=1, max=200, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="A")
                ),
                vol.Required(CONF_SOLAX_MAX_DISCHARGE_CURRENT_A, default=current_discharge_a): NumberSelector(
                    NumberSelectorConfig(min=1, max=200, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="A")
                ),
                vol.Optional(CONF_SOLAX_ENTITY_PREFIX, default=current_entity_prefix): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
            }),
            errors=errors,
            description_placeholders=description_placeholders or None,
        )

    async def async_step_saj_h2_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: SAJ H2 bridge settings."""
        from .inverters.saj_h2 import SajH2BatteryController

        saj_entries = self.hass.config_entries.async_entries("saj_h2_modbus")
        if not saj_entries:
            return self.async_abort(reason="saj_h2_not_installed")

        errors: dict[str, str] = {}

        if user_input is not None:
            selected_entry_id = user_input.get(CONF_SAJ_CONFIG_ENTRY_ID, "")
            capacity_kwh = user_input.get(
                CONF_SAJ_BATTERY_CAPACITY_KWH,
                DEFAULT_SAJ_BATTERY_CAPACITY_KWH,
            )
            inverter_rated_kw = user_input.get(
                CONF_SAJ_INVERTER_RATED_KW,
                DEFAULT_SAJ_INVERTER_RATED_KW,
            )
            try:
                ctrl = SajH2BatteryController(
                    self.hass,
                    saj_entry_id=selected_entry_id,
                    battery_capacity_kwh=float(capacity_kwh),
                    inverter_rated_kw=float(inverter_rated_kw),
                )
                await ctrl.connect()
                new_data = dict(self.config_entry.data)
                new_data[CONF_SAJ_CONFIG_ENTRY_ID] = selected_entry_id
                new_data[CONF_SAJ_BATTERY_CAPACITY_KWH] = float(capacity_kwh)
                new_data[CONF_SAJ_INVERTER_RATED_KW] = float(inverter_rated_kw)
                self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
                self._schedule_entry_reload()
                return self.async_create_entry(title="", data=dict(self.config_entry.options))
            except ValueError as exc:
                if "saj_missing_entities:" in str(exc):
                    errors["base"] = "saj_missing_entities"
                else:
                    errors["base"] = "saj_connect_failed"
            except Exception as exc:
                _LOGGER.error("SAJ H2 options error: %s", exc)
                errors["base"] = "saj_connect_failed"

        entry_options = {e.entry_id: e.title or e.entry_id for e in saj_entries}
        current_entry_id = self._get_option(
            CONF_SAJ_CONFIG_ENTRY_ID,
            self.config_entry.data.get(CONF_SAJ_CONFIG_ENTRY_ID, ""),
        )
        current_capacity = self._get_option(
            CONF_SAJ_BATTERY_CAPACITY_KWH,
            self.config_entry.data.get(
                CONF_SAJ_BATTERY_CAPACITY_KWH,
                DEFAULT_SAJ_BATTERY_CAPACITY_KWH,
            ),
        )
        current_rated_kw = self._get_option(
            CONF_SAJ_INVERTER_RATED_KW,
            self.config_entry.data.get(
                CONF_SAJ_INVERTER_RATED_KW,
                DEFAULT_SAJ_INVERTER_RATED_KW,
            ),
        )

        return self.async_show_form(
            step_id="saj_h2_connection",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_SAJ_CONFIG_ENTRY_ID,
                    default=current_entry_id,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in entry_options.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    CONF_SAJ_BATTERY_CAPACITY_KWH,
                    default=current_capacity,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=100,
                        step=0.1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="kWh",
                    )
                ),
                vol.Required(
                    CONF_SAJ_INVERTER_RATED_KW,
                    default=current_rated_kw,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=50,
                        step=0.5,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="kW",
                    )
                ),
            }),
            errors=errors,
        )

    async def async_step_fronius_reserva_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: Fronius GEN24 storage bridge settings."""
        from .inverters.fronius_reserva import FroniusReservaBatteryController

        fronius_entries = self.hass.config_entries.async_entries("fronius_modbus")
        if not fronius_entries:
            return self.async_abort(reason="fronius_reserva_not_installed")

        errors: dict[str, str] = {}
        description_placeholders: dict[str, str] = {}

        if user_input is not None:
            selected_entry_id = user_input.get(CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID, "")
            capacity_kwh = user_input.get(
                CONF_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
                DEFAULT_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
            )
            max_charge_kw = user_input.get(
                CONF_FRONIUS_RESERVA_MAX_CHARGE_KW,
                DEFAULT_FRONIUS_RESERVA_MAX_CHARGE_KW,
            )
            max_discharge_kw = user_input.get(
                CONF_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
                DEFAULT_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
            )
            try:
                ctrl = FroniusReservaBatteryController(
                    self.hass,
                    fronius_entry_id=selected_entry_id,
                    battery_capacity_kwh=float(capacity_kwh),
                    max_charge_kw=float(max_charge_kw),
                    max_discharge_kw=float(max_discharge_kw),
                )
                await ctrl.connect()
                new_data = dict(self.config_entry.data)
                new_data[CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID] = selected_entry_id
                new_data[CONF_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH] = float(capacity_kwh)
                new_data[CONF_FRONIUS_RESERVA_MAX_CHARGE_KW] = float(max_charge_kw)
                new_data[CONF_FRONIUS_RESERVA_MAX_DISCHARGE_KW] = float(max_discharge_kw)
                self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
                self._schedule_entry_reload()
                return self.async_create_entry(title="", data=dict(self.config_entry.options))
            except ValueError as exc:
                msg = str(exc)
                if "fronius_reserva_missing_entities:" in msg:
                    missing_list = msg.split(":", 1)[1]
                    errors["base"] = "fronius_reserva_missing_entities"
                    description_placeholders["first_missing"] = missing_list.split(",")[0].strip()
                else:
                    errors["base"] = "fronius_reserva_connect_failed"
            except Exception as exc:
                _LOGGER.error("Fronius GEN24 storage options error: %s", exc)
                errors["base"] = "fronius_reserva_connect_failed"

        entry_options = {e.entry_id: e.title or e.entry_id for e in fronius_entries}
        current_entry_id = self._get_option(
            CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID,
            self.config_entry.data.get(CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID, ""),
        )
        current_capacity = self._get_option(
            CONF_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
            self.config_entry.data.get(
                CONF_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
                DEFAULT_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
            ),
        )
        current_max_charge = self._get_option(
            CONF_FRONIUS_RESERVA_MAX_CHARGE_KW,
            self.config_entry.data.get(
                CONF_FRONIUS_RESERVA_MAX_CHARGE_KW,
                DEFAULT_FRONIUS_RESERVA_MAX_CHARGE_KW,
            ),
        )
        current_max_discharge = self._get_option(
            CONF_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
            self.config_entry.data.get(
                CONF_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
                DEFAULT_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
            ),
        )

        return self.async_show_form(
            step_id="fronius_reserva_connection",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_FRONIUS_RESERVA_CONFIG_ENTRY_ID,
                    default=current_entry_id,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in entry_options.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    CONF_FRONIUS_RESERVA_BATTERY_CAPACITY_KWH,
                    default=current_capacity,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=100,
                        step=0.1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="kWh",
                    )
                ),
                vol.Required(
                    CONF_FRONIUS_RESERVA_MAX_CHARGE_KW,
                    default=current_max_charge,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.1,
                        max=50,
                        step=0.1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="kW",
                    )
                ),
                vol.Required(
                    CONF_FRONIUS_RESERVA_MAX_DISCHARGE_KW,
                    default=current_max_discharge,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.1,
                        max=50,
                        step=0.1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="kW",
                    )
                ),
            }),
            errors=errors,
            description_placeholders=description_placeholders or None,
        )

    async def async_step_solplanet_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Update Solplanet inverter capacity and derived battery power limits."""
        from .inverters.solplanet import SolplanetBatteryController

        solplanet_entries = self.hass.config_entries.async_entries("solplanet")
        if not solplanet_entries:
            return self.async_abort(reason="solplanet_not_installed")

        errors: dict[str, str] = {}
        description_placeholders: dict[str, str] = {}
        if user_input is not None:
            pending = getattr(self, "_pending_solplanet_profile_updates", {})
            selected_entry_id = str(
                pending.get(CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID)
                or self._get_option(
                    CONF_SOLPLANET_CONFIG_ENTRY_ID,
                    self.config_entry.data.get(
                        CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID, ""
                    ),
                )
            )
            stored_capacity_kwh = self._get_option(CONF_SOLPLANET_BATTERY_CAPACITY_KWH)
            if stored_capacity_kwh is None:
                stored_capacity_kwh = _stored_wh_to_kwh(
                    self._get_option(CONF_OPTIMIZATION_BATTERY_CAPACITY_WH),
                    int(DEFAULT_SOLPLANET_BATTERY_CAPACITY_KWH * 1000),
                )
            capacity_kwh = float(stored_capacity_kwh)
            inverter_ac_limit_kw = float(
                user_input.get(
                    CONF_SOLPLANET_INVERTER_AC_LIMIT_KW,
                    self._get_option(
                        CONF_SOLPLANET_INVERTER_AC_LIMIT_KW,
                        DEFAULT_SOLPLANET_INVERTER_AC_LIMIT_KW,
                    ),
                )
            )
            efficiency_percent = float(
                user_input.get(
                    CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                    self._get_option(
                        CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                        self.config_entry.data.get(
                            CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                            DEFAULT_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                        ),
                    ),
                )
            )
            max_charge_kw = inverter_ac_limit_kw
            max_discharge_kw = inverter_ac_limit_kw
            try:
                await SolplanetBatteryController(
                    self.hass,
                    config_entry_id=selected_entry_id,
                    battery_capacity_kwh=capacity_kwh,
                    max_charge_kw=max_charge_kw,
                    max_discharge_kw=max_discharge_kw,
                    inverter_ac_limit_kw=inverter_ac_limit_kw,
                ).connect()
                if pending:
                    return await self._save_connection_profile_and_reload({
                        **pending,
                        CONF_SOLPLANET_CONFIG_ENTRY_ID: selected_entry_id,
                        CONF_SOLPLANET_BATTERY_CAPACITY_KWH: capacity_kwh,
                        CONF_SOLPLANET_INVERTER_AC_LIMIT_KW: inverter_ac_limit_kw,
                        CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT: efficiency_percent,
                        CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT: user_input.get(
                            CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                            DEFAULT_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                        ),
                    })
                new_data = dict(self.config_entry.data)
                new_data[CONF_SOLPLANET_CONFIG_ENTRY_ID] = selected_entry_id
                new_data[CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID] = selected_entry_id
                new_data[CONF_SOLPLANET_BATTERY_CAPACITY_KWH] = capacity_kwh
                new_data[CONF_SOLPLANET_INVERTER_AC_LIMIT_KW] = inverter_ac_limit_kw
                new_data[CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT] = efficiency_percent
                new_data[CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT] = user_input.get(
                    CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                    self._get_option(
                        CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                        DEFAULT_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                    ),
                )
                new_options = dict(self.config_entry.options)
                # Options take precedence at setup, so keep any override in step.
                for key in (
                    CONF_SOLPLANET_CONFIG_ENTRY_ID,
                    CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID,
                    CONF_SOLPLANET_BATTERY_CAPACITY_KWH,
                    CONF_SOLPLANET_INVERTER_AC_LIMIT_KW,
                ):
                    if key in new_options:
                        new_options[key] = new_data[key]
                new_options.pop(CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT, None)
                new_options.pop(CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT, None)
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data, options=new_options
                )
                self._schedule_entry_reload()
                return self.async_create_entry(
                    title="", data=new_options
                )
            except ValueError as exc:
                msg = str(exc)
                if "solplanet_missing_entities:" in msg:
                    errors["base"] = "solplanet_missing_entities"
                    description_placeholders["first_missing"] = msg.split(":", 1)[1].split(",")[0]
                elif "solplanet_schedule_service_unavailable" in msg:
                    errors["base"] = "solplanet_schedule_service_unavailable"
                else:
                    errors["base"] = "solplanet_connect_failed"
            except Exception as exc:
                _LOGGER.error("Solplanet battery options error: %s", exc)
                errors["base"] = "solplanet_connect_failed"

        return self.async_show_form(
            step_id="solplanet_connection",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SOLPLANET_INVERTER_AC_LIMIT_KW,
                        default=self._get_option(
                            CONF_SOLPLANET_INVERTER_AC_LIMIT_KW,
                            self.config_entry.data.get(
                                CONF_SOLPLANET_INVERTER_AC_LIMIT_KW,
                                DEFAULT_SOLPLANET_INVERTER_AC_LIMIT_KW,
                            ),
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=250,
                            step=0.1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="kW",
                        )
                    ),
                    vol.Required(
                        CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                        default=self._get_option(
                            CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                            self.config_entry.data.get(
                                CONF_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                                DEFAULT_SOLPLANET_INVERTER_EFFICIENCY_PERCENT,
                            ),
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=50,
                            max=100,
                            step=0.1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="%",
                        )
                    ),
                    vol.Required(
                        CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                        default=self._get_option(
                            CONF_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                            DEFAULT_SOLPLANET_DYNAMIC_EXPORT_ADJUSTMENT,
                        ),
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders=description_placeholders or None,
        )

    async def async_step_neovolt_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: Neovolt bridge settings."""
        from .inverters.neovolt import NeovoltFleetBatteryController

        neovolt_entries = self.hass.config_entries.async_entries("neovolt")
        if not neovolt_entries:
            return self.async_abort(reason="neovolt_not_installed")

        errors: dict[str, str] = {}

        if user_input is not None:
            if len(neovolt_entries) == 1:
                selected_entry_ids = [neovolt_entries[0].entry_id]
            else:
                selected_entry_ids = _normalize_neovolt_entry_ids(
                    user_input.get(CONF_NEOVOLT_CONFIG_ENTRY_IDS),
                    user_input.get(CONF_NEOVOLT_CONFIG_ENTRY_ID),
                )
            max_charge_kw = user_input.get(
                CONF_NEOVOLT_MAX_CHARGE_KW,
                DEFAULT_NEOVOLT_MAX_CHARGE_KW,
            )
            max_discharge_kw = user_input.get(
                CONF_NEOVOLT_MAX_DISCHARGE_KW,
                DEFAULT_NEOVOLT_MAX_DISCHARGE_KW,
            )
            surplus_balancer_mode = user_input.get(
                CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                DEFAULT_NEOVOLT_SURPLUS_BALANCER_MODE,
            )
            soc_balance_tolerance = user_input.get(
                CONF_NEOVOLT_SOC_BALANCE_TOLERANCE,
                DEFAULT_NEOVOLT_SOC_BALANCE_TOLERANCE,
            )
            try:
                battery_capacities_text = _normalize_neovolt_capacities_text(
                    user_input.get(CONF_NEOVOLT_BATTERY_CAPACITIES_KWH)
                )
                battery_capacities_kwh = _parse_neovolt_capacities_kwh(
                    battery_capacities_text,
                    len(selected_entry_ids),
                )
                ctrl = NeovoltFleetBatteryController(
                    self.hass,
                    neovolt_entry_ids=selected_entry_ids,
                    max_charge_kw=float(max_charge_kw),
                    max_discharge_kw=float(max_discharge_kw),
                    surplus_balancer_mode=str(surplus_balancer_mode),
                    soc_balance_tolerance_pct=float(soc_balance_tolerance),
                    battery_capacities_kwh=battery_capacities_kwh,
                )
                await ctrl.connect()
                new_data = dict(self.config_entry.data)
                new_data[CONF_NEOVOLT_CONFIG_ENTRY_ID] = selected_entry_ids[0]
                new_data[CONF_NEOVOLT_CONFIG_ENTRY_IDS] = selected_entry_ids
                new_data[CONF_NEOVOLT_MAX_CHARGE_KW] = float(max_charge_kw)
                new_data[CONF_NEOVOLT_MAX_DISCHARGE_KW] = float(max_discharge_kw)
                new_data[CONF_NEOVOLT_BATTERY_CAPACITIES_KWH] = battery_capacities_kwh
                if battery_capacities_text:
                    new_data[CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW] = (
                        battery_capacities_text
                    )
                else:
                    new_data.pop(CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW, None)
                new_data[CONF_NEOVOLT_SURPLUS_BALANCER_MODE] = str(surplus_balancer_mode)
                new_data[CONF_NEOVOLT_SOC_BALANCE_TOLERANCE] = float(soc_balance_tolerance)
                self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
                new_options = dict(self.config_entry.options)
                new_options[CONF_NEOVOLT_CONFIG_ENTRY_ID] = selected_entry_ids[0]
                new_options[CONF_NEOVOLT_CONFIG_ENTRY_IDS] = selected_entry_ids
                new_options[CONF_NEOVOLT_MAX_CHARGE_KW] = float(max_charge_kw)
                new_options[CONF_NEOVOLT_MAX_DISCHARGE_KW] = float(max_discharge_kw)
                new_options[CONF_NEOVOLT_BATTERY_CAPACITIES_KWH] = battery_capacities_kwh
                if battery_capacities_text:
                    new_options[CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW] = (
                        battery_capacities_text
                    )
                else:
                    new_options.pop(CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW, None)
                new_options[CONF_NEOVOLT_SURPLUS_BALANCER_MODE] = str(
                    surplus_balancer_mode
                )
                new_options[CONF_NEOVOLT_SOC_BALANCE_TOLERANCE] = float(
                    soc_balance_tolerance
                )
                self._schedule_entry_reload()
                return self.async_create_entry(title="", data=new_options)
            except ValueError as exc:
                if "capacity_" in str(exc):
                    errors["base"] = "neovolt_capacity_invalid"
                elif "neovolt_missing_entities:" in str(exc):
                    errors["base"] = "neovolt_missing_entities"
                else:
                    errors["base"] = "neovolt_connect_failed"
            except Exception as exc:
                _LOGGER.error("Neovolt options error: %s", exc)
                errors["base"] = "neovolt_connect_failed"

        entry_options = {e.entry_id: e.title or e.entry_id for e in neovolt_entries}
        current_entry_ids = _normalize_neovolt_entry_ids(
            self._get_option(
                CONF_NEOVOLT_CONFIG_ENTRY_IDS,
                self.config_entry.data.get(CONF_NEOVOLT_CONFIG_ENTRY_IDS),
            ),
            self._get_option(
                CONF_NEOVOLT_CONFIG_ENTRY_ID,
                self.config_entry.data.get(CONF_NEOVOLT_CONFIG_ENTRY_ID, ""),
            ),
        )
        if not current_entry_ids and entry_options:
            current_entry_ids = [next(iter(entry_options))]
        current_max_charge_kw = self._get_option(
            CONF_NEOVOLT_MAX_CHARGE_KW,
            self.config_entry.data.get(
                CONF_NEOVOLT_MAX_CHARGE_KW,
                DEFAULT_NEOVOLT_MAX_CHARGE_KW,
            ),
        )
        current_max_discharge_kw = self._get_option(
            CONF_NEOVOLT_MAX_DISCHARGE_KW,
            self.config_entry.data.get(
                CONF_NEOVOLT_MAX_DISCHARGE_KW,
                DEFAULT_NEOVOLT_MAX_DISCHARGE_KW,
            ),
        )
        current_surplus_balancer_mode = self._get_option(
            CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
            self.config_entry.data.get(
                CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                DEFAULT_NEOVOLT_SURPLUS_BALANCER_MODE,
            ),
        )
        current_soc_balance_tolerance = self._get_option(
            CONF_NEOVOLT_SOC_BALANCE_TOLERANCE,
            self.config_entry.data.get(
                CONF_NEOVOLT_SOC_BALANCE_TOLERANCE,
                DEFAULT_NEOVOLT_SOC_BALANCE_TOLERANCE,
            ),
        )
        current_battery_capacities = _format_neovolt_capacities_kwh(
            self._get_option(
                CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW,
                self.config_entry.data.get(
                    CONF_NEOVOLT_BATTERY_CAPACITIES_KWH_RAW,
                    self.config_entry.data.get(CONF_NEOVOLT_BATTERY_CAPACITIES_KWH, []),
                ),
            )
        )

        return self.async_show_form(
            step_id="neovolt_connection",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_NEOVOLT_CONFIG_ENTRY_IDS,
                    default=current_entry_ids,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in entry_options.items()
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    CONF_NEOVOLT_MAX_CHARGE_KW,
                    default=current_max_charge_kw,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.5,
                        max=50,
                        step=0.1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="kW",
                    )
                ),
                vol.Required(
                    CONF_NEOVOLT_MAX_DISCHARGE_KW,
                    default=current_max_discharge_kw,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.5,
                        max=50,
                        step=0.1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="kW",
                    )
                ),
                vol.Optional(
                    CONF_NEOVOLT_BATTERY_CAPACITIES_KWH,
                    default=current_battery_capacities,
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Required(
                    CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                    default=current_surplus_balancer_mode,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=mode, label=mode.title())
                            for mode in NEOVOLT_SURPLUS_BALANCER_MODES
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(
                    CONF_NEOVOLT_SOC_BALANCE_TOLERANCE,
                    default=current_soc_balance_tolerance,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=30,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="%",
                    )
                ),
            }),
            errors=errors,
        )

    async def async_step_solaredge_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: SolarEdge Modbus curtailment settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = (user_input.get(CONF_SOLAREDGE_HOST) or "").strip()
            port = int(user_input.get(CONF_SOLAREDGE_PORT, DEFAULT_SOLAREDGE_PORT))
            slave_id = int(
                user_input.get(CONF_SOLAREDGE_SLAVE_ID, DEFAULT_SOLAREDGE_SLAVE_ID)
            )
            rated_power_w = float(
                user_input.get(
                    CONF_SOLAREDGE_RATED_POWER_W, DEFAULT_SOLAREDGE_RATED_POWER_W
                )
            )
            entity_prefix = (
                user_input.get(CONF_SOLAREDGE_ENTITY_PREFIX) or ""
            ).strip()
            from .inverters.solaredge import (
                format_follower_unit_ids,
                parse_follower_unit_ids,
            )

            follower_unit_ids = str(
                user_input.get(CONF_SOLAREDGE_FOLLOWER_UNIT_IDS) or ""
            ).strip()
            if follower_unit_ids:
                try:
                    follower_unit_ids = format_follower_unit_ids(
                        parse_follower_unit_ids(
                            follower_unit_ids, primary_unit_id=slave_id
                        )
                    )
                except (TypeError, ValueError):
                    follower_unit_ids = ""
                    errors[CONF_SOLAREDGE_FOLLOWER_UNIT_IDS] = (
                        "solaredge_follower_unit_ids_invalid"
                    )

            if errors:
                pass
            elif rated_power_w <= 0:
                errors["base"] = "solaredge_rated_power_required"
            elif not host and not entity_prefix:
                errors["base"] = "solaredge_host_required"
            else:
                from .inverters.solaredge import SolarEdgeController

                controller = SolarEdgeController(
                    host=host,
                    port=port,
                    slave_id=slave_id,
                    rated_power_w=rated_power_w,
                    entity_prefix=entity_prefix,
                    hass=self.hass,
                    follower_unit_ids=follower_unit_ids,
                )
                try:
                    if not await controller.connect():
                        errors["base"] = "solaredge_connect_failed"
                finally:
                    try:
                        await controller.disconnect()
                    except Exception:
                        pass

                if not errors:
                    updates = {
                        CONF_SOLAREDGE_HOST: host,
                        CONF_SOLAREDGE_PORT: port,
                        CONF_SOLAREDGE_SLAVE_ID: slave_id,
                        CONF_SOLAREDGE_RATED_POWER_W: rated_power_w,
                        CONF_SOLAREDGE_FOLLOWER_UNIT_IDS: follower_unit_ids,
                        CONF_SOLAREDGE_ENTITY_PREFIX: entity_prefix,
                        CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED: user_input.get(
                            CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED, False
                        ),
                    }
                    new_data = {**self.config_entry.data, **updates}
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=new_data
                    )
                    new_options = {**self.config_entry.options, **updates}
                    self._schedule_entry_reload()
                    return self.async_create_entry(title="", data=new_options)

        return self.async_show_form(
            step_id="solaredge_connection",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_SOLAREDGE_HOST,
                        default=self._get_option(CONF_SOLAREDGE_HOST, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SOLAREDGE_PORT,
                        default=self._get_option(
                            CONF_SOLAREDGE_PORT, DEFAULT_SOLAREDGE_PORT
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_SOLAREDGE_SLAVE_ID,
                        default=self._get_option(
                            CONF_SOLAREDGE_SLAVE_ID, DEFAULT_SOLAREDGE_SLAVE_ID
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=247, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_SOLAREDGE_RATED_POWER_W,
                        default=self._get_option(
                            CONF_SOLAREDGE_RATED_POWER_W,
                            DEFAULT_SOLAREDGE_RATED_POWER_W,
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=100000, step=1, unit_of_measurement="W",
                        mode=NumberSelectorMode.BOX,
                    )),
                    # Suggested, not default: a cleared field must stay cleared.
                    vol.Optional(
                        CONF_SOLAREDGE_FOLLOWER_UNIT_IDS,
                        description={"suggested_value": str((user_input or {}).get(
                            CONF_SOLAREDGE_FOLLOWER_UNIT_IDS,
                            self._get_option(CONF_SOLAREDGE_FOLLOWER_UNIT_IDS, ""),
                        ) or "")},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SOLAREDGE_ENTITY_PREFIX,
                        default=self._get_option(CONF_SOLAREDGE_ENTITY_PREFIX, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED,
                        default=self._get_option(
                            CONF_SOLAREDGE_DC_CURTAILMENT_ENABLED, False
                        ),
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
        )

    async def async_step_optimization(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure all optimizer settings in one internally grouped form."""
        return await self._async_optimization_section("optimization", user_input)

    async def _async_optimization_section(
        self,
        section: str,
        user_input: dict[str, Any] | None,
        *,
        form_step_id: str = "optimization",
    ) -> FlowResult:
        """Render or save one ownership-based settings section."""
        self._active_optimization_section = section
        if user_input is None:
            return await self._async_step_optimization(
                None,
                form_step_id=form_step_id,
            )

        submitted: dict[str, Any] = {}
        for key, value in user_input.items():
            if key in {
                "core_goals",
                "reserve_controls",
                "battery_forecast_inputs",
                "backup_v2x",
                "grid_charging",
                "battery_export",
                "site_dispatch",
                "ai_explanations",
            } and isinstance(value, dict):
                submitted.update(value)
            else:
                submitted[key] = value
        # Another client, options flow, or Auto-Apply may have changed a hidden
        # setting while this section was open. Rebuild the live snapshot before
        # merging so saving one owner cannot replay another owner's old values.
        await self._async_step_optimization(None, form_step_id=form_step_id)
        visible_fields = getattr(self, "_optimization_visible_fields", set())
        # Every rendered field belongs to this submission. An omitted optional
        # value means the user cleared it, so it must still reach persistence
        # and the live coordinator.
        self._optimization_submitted_fields = set(visible_fields)
        if CONF_BATTERY_GOAL in visible_fields:
            # The goal select owns both stored goal flags.
            self._optimization_submitted_fields.update(
                {CONF_PROFIT_MAX_ENABLED, CONF_COST_NEUTRAL_ENABLED}
            )
        return await self._async_step_optimization(
            merge_optimization_section_input(
                getattr(self, "_optimization_form_values", {}),
                visible_fields,
                submitted,
            ),
            form_step_id=form_step_id,
        )

    async def async_step_optimizer_access(self, user_input=None):
        """Pair this server without storing account/password credentials in HA."""
        from .licensing.manager import async_get_manager
        from .licensing.runtime import PairingConflict
        from .licensing.presentation import optimizer_access_description
        manager = await async_get_manager(self.hass)
        errors = {}
        if user_input is not None:
            try:
                action = user_input.get("action")
                if action == "start_pairing":
                    response = await manager.start_pairing()
                    self._license_pairing_code = response["pairing_code"]
                elif action == "finish_pairing":
                    code = getattr(self, "_license_pairing_code", None)
                    if code:
                        await manager.finish_pairing(code)
                        self._license_pairing_code = None
                    else:
                        errors["base"] = "optimizer_pairing_no_code"
                elif action == "refresh":
                    await manager.maintain(force=True)
                    await manager.reconcile_entries()
                elif action == "resume":
                    await manager.resume_entry(self.config_entry.entry_id)
                elif action == "reset_pairing":
                    await manager.reset_pairing()
                    self._license_pairing_code = None
            except PairingConflict as error:
                errors["base"] = f"optimizer_{error}"
            except Exception:
                errors["base"] = "optimizer_access_unavailable"
        status = manager.status(self.config_entry.entry_id)
        if hasattr(manager, "async_referrals"):
            status["referrals"] = await manager.async_referrals()
        description = optimizer_access_description(status, getattr(self, "_license_pairing_code", None))
        if errors.get("base") in (
            "optimizer_pairing_no_code", "optimizer_pairing_not_completed", "optimizer_installation_slot_in_use",
        ):
            description["next_step"] = ""  # The error supplies the next step for this attempt.
        return self.async_show_form(
            step_id="optimizer_access",
            data_schema=vol.Schema({vol.Required("action", default="refresh"): SelectSelector(SelectSelectorConfig(
                options=[
                    {"value": "start_pairing", "label": "Start pairing"},
                    {"value": "finish_pairing", "label": "Finish pairing"},
                    {"value": "refresh", "label": "Refresh access"},
                    {"value": "resume", "label": "Resume optimisation"},
                    {"value": "reset_pairing", "label": "Reset pairing"},
                ], mode=SelectSelectorMode.DROPDOWN,
            ))}),
            errors=errors,
            description_placeholders=description,
        )

    async def _async_step_optimization(
        self,
        user_input: dict[str, Any] | None = None,
        *,
        form_step_id: str = "optimization",
        errors: dict[str, str] | None = None,
    ) -> FlowResult:
        """Menu handler: optimization provider and backup reserve settings."""
        if user_input is not None and CONF_BATTERY_GOAL in user_input:
            # Expand the goal select into the stored flags so every save and
            # live-apply path sees both goal settings as submitted.
            profit_max, cost_neutral = battery_goal_flags(user_input)
            user_input = {
                **user_input,
                CONF_PROFIT_MAX_ENABLED: profit_max,
                CONF_COST_NEUTRAL_ENABLED: cost_neutral,
            }
        battery_system = self._effective_battery_system()
        is_tesla = battery_system == BATTERY_SYSTEM_TESLA
        from .powerwall_host import local_battery_dispatch_configured
        supports_spread = not is_tesla or local_battery_dispatch_configured(self.config_entry.data)
        is_custom = battery_system == BATTERY_SYSTEM_CUSTOM
        is_sungrow_ihomemanager = (
            battery_system == BATTERY_SYSTEM_SUNGROW
            and self._get_option(
                CONF_SUNGROW_CONNECTION_TYPE,
                SUNGROW_CONNECTION_DIRECT,
            )
            == SUNGROW_CONNECTION_IHOMEMANAGER
        )
        if user_input is not None:
            if is_tesla:
                current_buy, current_sell = configured_force_discharge_prices(
                    self.config_entry.data
                )
                try:
                    discharge_buy, discharge_sell = validate_force_discharge_prices(
                        user_input.get(CONF_TESLA_FORCE_DISCHARGE_BUY_PRICE, current_buy),
                        user_input.get(CONF_TESLA_FORCE_DISCHARGE_SELL_PRICE, current_sell),
                    )
                except ValueError:
                    return await self._async_step_optimization(
                        None,
                        form_step_id=form_step_id,
                        errors={"base": "tesla_force_discharge_prices_invalid"},
                    )
            optimization_provider = user_input.get(
                CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_NATIVE
            )
            if is_custom:
                optimization_provider = OPT_PROVIDER_POWERSYNC
            optimization_enabled = bool(
                user_input.get(
                    CONF_OPTIMIZATION_ENABLED,
                    optimization_provider == OPT_PROVIDER_POWERSYNC,
                )
            )
            auto_apply_reserve_enabled = bool(
                user_input.get(CONF_OPTIMIZATION_AUTO_APPLY_RESERVE, False)
            )
            previous_auto_apply_reserve_enabled = bool(
                self._get_option(
                    CONF_OPTIMIZATION_AUTO_APPLY_RESERVE,
                    self.config_entry.data.get(
                        CONF_OPTIMIZATION_AUTO_APPLY_RESERVE, False
                    ),
                )
            )
            previous_monitoring_mode = bool(
                self._get_option(
                    CONF_MONITORING_MODE,
                    self.config_entry.data.get(CONF_MONITORING_MODE, False),
                )
            )
            if optimization_provider != OPT_PROVIDER_POWERSYNC:
                optimization_enabled = False
                auto_apply_reserve_enabled = False
            if is_custom:
                optimization_enabled = True
            new_data = dict(self.config_entry.data)
            new_options = dict(self.config_entry.options)
            if is_tesla:
                # Force-tariff creation reads entry.data for both manual and
                # optimiser dispatch, including when native mode is selected.
                new_data[CONF_TESLA_FORCE_DISCHARGE_BUY_PRICE] = discharge_buy
                new_data[CONF_TESLA_FORCE_DISCHARGE_SELL_PRICE] = discharge_sell
            for ai_key in (
                CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER,
                CONF_OPTIMIZATION_AI_SUMMARY_API_KEY,
                CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT,
                CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL,
                CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_TIMEOUT,
                CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL,
                CONF_OPTIMIZATION_AI_SUMMARY_OPENAI_MODEL,
                CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH,
                CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH_INTERVAL,
            ):
                if ai_key not in new_options and ai_key in new_data:
                    new_options[ai_key] = new_data[ai_key]
            try:
                new_options, _ = apply_ai_summary_settings(
                    new_options,
                    {
                        "ai_summary_provider": user_input.get(
                            CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER,
                            DEFAULT_OPTIMIZATION_AI_SUMMARY_PROVIDER,
                        ),
                        "ai_summary_api_key": user_input.get(
                            CONF_OPTIMIZATION_AI_SUMMARY_API_KEY,
                            "",
                        ),
                        "clear_ai_summary_api_key": user_input.get(
                            CONF_OPTIMIZATION_AI_SUMMARY_CLEAR_API_KEY,
                            False,
                        ),
                        "ai_summary_local_endpoint": user_input.get(
                            CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT, ""
                        ),
                        "ai_summary_local_timeout": int(user_input.get(CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_TIMEOUT, configured_local_timeout(self.config_entry))),
                        "ai_summary_local_model": user_input.get(
                            CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL, ""
                        ),
                        "ai_summary_openrouter_model": user_input.get(
                            CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL, ""
                        ),
                        "ai_summary_openai_model": user_input.get(
                            CONF_OPTIMIZATION_AI_SUMMARY_OPENAI_MODEL, configured_openai_model(self.config_entry)
                        ),
                        "ai_summary_auto_refresh_interval": int(user_input.get(
                            CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH_INTERVAL, configured_auto_refresh_interval(self.config_entry)
                        )),
                        "ai_summary_auto_refresh": user_input.get(
                            CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH, False
                        ),
                    },
                )
                new_data.pop(CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER, None)
                new_data.pop(CONF_OPTIMIZATION_AI_SUMMARY_API_KEY, None)
                new_data.pop(CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT, None)
                new_data.pop(CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_TIMEOUT, None)
                new_data.pop(CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL, None)
                new_data.pop(CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL, None)
                new_data.pop(CONF_OPTIMIZATION_AI_SUMMARY_OPENAI_MODEL, None)
                new_data.pop(CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH, None)
                new_data.pop(CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH_INTERVAL, None)
            except AISummaryError:
                return await self._async_step_optimization(
                    None,
                    form_step_id=form_step_id,
                    errors={"base": "invalid_ai_summary_settings"},
                )
            new_data[CONF_OPTIMIZATION_PROVIDER] = optimization_provider
            new_options[CONF_OPTIMIZATION_ENABLED] = optimization_enabled
            new_data[CONF_OPTIMIZATION_AUTO_APPLY_RESERVE] = auto_apply_reserve_enabled
            new_options[CONF_OPTIMIZATION_AUTO_APPLY_RESERVE] = auto_apply_reserve_enabled
            monitoring_mode = bool(user_input.get(CONF_MONITORING_MODE, False))
            if is_custom or is_sungrow_ihomemanager or tesla_electric.is_active(
                self.config_entry.data, self.config_entry.options
            ):
                monitoring_mode = True
            new_data[CONF_MONITORING_MODE] = monitoring_mode
            new_options[CONF_MONITORING_MODE] = monitoring_mode
            submitted_fields = getattr(
                self,
                "_optimization_submitted_fields",
                set(user_input),
            )
            daily_supply_charge = max(
                0.0,
                float(user_input.get(CONF_DAILY_SUPPLY_CHARGE, 0.0) or 0.0),
            )
            if CONF_DAILY_SUPPLY_CHARGE in submitted_fields:
                # Dashboard billing also uses this setting in native mode.
                new_data[CONF_DAILY_SUPPLY_CHARGE] = daily_supply_charge
                new_options[CONF_DAILY_SUPPLY_CHARGE] = daily_supply_charge
            # Blank (omitted) clears the target: chase the supply charge.
            _target_ok, cost_neutral_daily_target = (
                parse_cost_neutral_daily_target(
                    user_input.get(CONF_COST_NEUTRAL_DAILY_TARGET)
                )
            )
            if not _target_ok:
                cost_neutral_daily_target = None
            if CONF_COST_NEUTRAL_DAILY_TARGET in submitted_fields:
                new_data[CONF_COST_NEUTRAL_DAILY_TARGET] = (
                    cost_neutral_daily_target
                )
                new_options[CONF_COST_NEUTRAL_DAILY_TARGET] = (
                    cost_neutral_daily_target
                )
            if optimization_provider != OPT_PROVIDER_POWERSYNC:
                new_data[CONF_OPTIMIZATION_DISABLE_IDLE] = False
                new_options[CONF_OPTIMIZATION_DISABLE_IDLE] = False
            if battery_system == BATTERY_SYSTEM_NEOVOLT:
                surplus_balancer_mode = user_input.get(
                    CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                    self._get_option(
                        CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                        self.config_entry.data.get(
                            CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                            DEFAULT_NEOVOLT_SURPLUS_BALANCER_MODE,
                        ),
                    ),
                )
                new_data[CONF_NEOVOLT_SURPLUS_BALANCER_MODE] = str(surplus_balancer_mode)
                new_options[CONF_NEOVOLT_SURPLUS_BALANCER_MODE] = str(
                    surplus_balancer_mode
                )
            if optimization_provider == OPT_PROVIDER_POWERSYNC:
                default_capacity_wh, default_charge_w, default_discharge_w = (
                    _default_optimizer_specs_for(
                        battery_system
                    )
                )
                default_capacity_kwh = default_capacity_wh / 1000
                default_charge_kw = default_charge_w / 1000
                default_discharge_kw = default_discharge_w / 1000
                backup_reserve = (
                    user_input.get(
                        CONF_OPTIMIZATION_BACKUP_RESERVE,
                        int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
                    )
                    / 100.0
                )
                current_manual_reserve = self._get_option(
                    CONF_OPTIMIZATION_MANUAL_RESERVE,
                    self.config_entry.data.get(CONF_OPTIMIZATION_MANUAL_RESERVE),
                )
                if current_manual_reserve is None:
                    current_manual_reserve = backup_reserve
                elif current_manual_reserve > 1:
                    current_manual_reserve = current_manual_reserve / 100.0
                if (
                    not auto_apply_reserve_enabled
                    and previous_auto_apply_reserve_enabled
                ):
                    backup_reserve = current_manual_reserve
                manual_reserve = (
                    backup_reserve
                    if auto_apply_reserve_enabled
                    else current_manual_reserve
                )
                hardware_backup_reserve = (
                    user_input.get(
                        CONF_HARDWARE_BACKUP_RESERVE,
                        int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
                    )
                    / 100.0
                )
                capacity_wh = _form_kwh_to_wh(
                    user_input.get(CONF_OPTIMIZATION_BATTERY_CAPACITY_WH),
                    default_capacity_kwh,
                )
                charge_w = _form_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_MAX_CHARGE_W),
                    default_charge_kw,
                )
                discharge_w = _form_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_MAX_DISCHARGE_W),
                    default_discharge_kw,
                )
                max_grid_export_w = _form_optional_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W)
                )
                max_grid_import_w = _form_optional_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W)
                )
                max_grid_charge_price = _form_optional_cents_to_price(
                    user_input.get(CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE)
                )
                min_export_price = _form_nonnegative_cents_to_price(
                    user_input.get(CONF_OPTIMIZATION_MIN_EXPORT_PRICE)
                )
                backup_energy_wh = _form_kwh_to_wh(
                    user_input.get(CONF_OPTIMIZATION_BACKUP_ENERGY_WH),
                    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_WH / 1000,
                )
                backup_energy_max_power_w = _form_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W),
                    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W / 1000,
                )
                backup_energy_start = str(
                    user_input.get(
                        CONF_OPTIMIZATION_BACKUP_ENERGY_START,
                        DEFAULT_OPTIMIZATION_BACKUP_ENERGY_START,
                    )
                ).strip()
                backup_energy_end = str(
                    user_input.get(
                        CONF_OPTIMIZATION_BACKUP_ENERGY_END,
                        DEFAULT_OPTIMIZATION_BACKUP_ENERGY_END,
                    )
                ).strip()
                grid_charge_soc_cap = _form_percent_to_ratio(
                    user_input.get(CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP),
                    1.0,
                )
                allow_grid_charge = user_input.get(
                    CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
                    True,
                )
                try:
                    grid_charge_blackout_windows = (
                        normalize_grid_charge_blackout_windows(
                            user_input.get(
                                CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS,
                                [],
                            )
                        )
                    )
                except ValueError:
                    return await self._async_step_optimization(
                        None,
                        form_step_id=form_step_id,
                        errors={
                            CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS:
                                "invalid_grid_charge_blackout_windows"
                        },
                    )
                amber_forecast_confidence_enabled = user_input.get(
                    CONF_AMBER_FORECAST_CONFIDENCE_ENABLED,
                    self._get_option(CONF_AMBER_FORECAST_CONFIDENCE_ENABLED, DEFAULT_AMBER_FORECAST_CONFIDENCE_ENABLED),
                ) is True
                profit_max_enabled, cost_neutral_enabled = battery_goal_flags(
                    user_input
                )
                charge_by_time_enabled = bool(
                    user_input.get(CONF_CHARGE_BY_TIME_ENABLED, False)
                )
                charge_by_time_target_time = user_input.get(
                    CONF_CHARGE_BY_TIME_TARGET_TIME,
                    DEFAULT_CHARGE_BY_TIME_TARGET_TIME,
                )
                charge_by_time_target_soc = _form_percent_to_ratio(
                    user_input.get(CONF_CHARGE_BY_TIME_TARGET_SOC),
                    DEFAULT_CHARGE_BY_TIME_TARGET_SOC,
                )
                disable_idle = bool(
                    user_input.get(CONF_OPTIMIZATION_DISABLE_IDLE, False)
                )
                battery_efficiency_learning_enabled = bool(
                    user_input.get(
                        CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING,
                        True,
                    )
                )
                new_data[CONF_OPTIMIZATION_COST_FUNCTION] = COST_FUNCTION_COST
                new_options[CONF_OPTIMIZATION_COST_FUNCTION] = COST_FUNCTION_COST
                new_data[CONF_OPTIMIZATION_BACKUP_RESERVE] = backup_reserve
                new_options[CONF_OPTIMIZATION_BACKUP_RESERVE] = backup_reserve
                new_data[CONF_OPTIMIZATION_MANUAL_RESERVE] = manual_reserve
                new_options[CONF_OPTIMIZATION_MANUAL_RESERVE] = manual_reserve
                new_data[CONF_HARDWARE_BACKUP_RESERVE] = hardware_backup_reserve
                new_options[CONF_HARDWARE_BACKUP_RESERVE] = hardware_backup_reserve
                new_options.pop("_user_backup_reserve", None)
                new_data[CONF_OPTIMIZATION_BATTERY_CAPACITY_WH] = capacity_wh
                new_options[CONF_OPTIMIZATION_BATTERY_CAPACITY_WH] = capacity_wh
                new_data[CONF_OPTIMIZATION_MAX_CHARGE_W] = charge_w
                new_options[CONF_OPTIMIZATION_MAX_CHARGE_W] = charge_w
                new_data[CONF_OPTIMIZATION_MAX_DISCHARGE_W] = discharge_w
                new_options[CONF_OPTIMIZATION_MAX_DISCHARGE_W] = discharge_w
                if max_grid_export_w is None:
                    new_data.pop(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W, None)
                    new_options.pop(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W, None)
                else:
                    new_data[CONF_OPTIMIZATION_MAX_GRID_EXPORT_W] = max_grid_export_w
                    new_options[CONF_OPTIMIZATION_MAX_GRID_EXPORT_W] = max_grid_export_w
                # Blank uses the battery's own limit; 0 kW means no grid import.
                if max_grid_import_w is None:
                    new_data.pop(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W, None)
                    new_options.pop(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W, None)
                else:
                    new_data[CONF_OPTIMIZATION_MAX_GRID_IMPORT_W] = max_grid_import_w
                    new_options[CONF_OPTIMIZATION_MAX_GRID_IMPORT_W] = max_grid_import_w
                if max_grid_charge_price is None:
                    new_data.pop(CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE, None)
                    new_options.pop(CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE, None)
                else:
                    new_data[CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE] = (
                        max_grid_charge_price
                    )
                    new_options[CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE] = (
                        max_grid_charge_price
                    )
                new_data[CONF_OPTIMIZATION_MIN_EXPORT_PRICE] = min_export_price
                new_options[CONF_OPTIMIZATION_MIN_EXPORT_PRICE] = min_export_price
                new_data[CONF_OPTIMIZATION_BACKUP_ENERGY_WH] = backup_energy_wh
                new_options[CONF_OPTIMIZATION_BACKUP_ENERGY_WH] = backup_energy_wh
                new_data[CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W] = (
                    backup_energy_max_power_w
                )
                new_options[CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W] = (
                    backup_energy_max_power_w
                )
                new_data[CONF_OPTIMIZATION_BACKUP_ENERGY_START] = backup_energy_start
                new_options[CONF_OPTIMIZATION_BACKUP_ENERGY_START] = (
                    backup_energy_start
                )
                new_data[CONF_OPTIMIZATION_BACKUP_ENERGY_END] = backup_energy_end
                new_options[CONF_OPTIMIZATION_BACKUP_ENERGY_END] = backup_energy_end
                new_data[CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP] = grid_charge_soc_cap
                new_options[CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP] = grid_charge_soc_cap
                new_data[CONF_OPTIMIZATION_ALLOW_GRID_CHARGE] = allow_grid_charge
                new_options[CONF_OPTIMIZATION_ALLOW_GRID_CHARGE] = allow_grid_charge
                new_data[CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS] = (
                    grid_charge_blackout_windows
                )
                new_options[CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS] = (
                    grid_charge_blackout_windows
                )
                spread_export_enabled = (
                    False
                    if not supports_spread
                    else bool(
                        user_input.get(CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED, False)
                    )
                )
                spread_import_enabled = (
                    False
                    if not supports_spread
                    else bool(
                        user_input.get(CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED, False)
                    )
                )
                ev_integration_enabled = bool(
                    user_input.get(CONF_OPTIMIZATION_EV_INTEGRATION, False)
                )
                load_entity = _normalize_optional_entity(
                    user_input.get(CONF_OPTIMIZATION_LOAD_ENTITY)
                )
                planned_ev_load_entity = _normalize_optional_entity(
                    user_input.get(CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY)
                )
                new_data[CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED] = spread_export_enabled
                new_options[CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED] = spread_export_enabled
                new_data[CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED] = spread_import_enabled
                new_options[CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED] = spread_import_enabled
                new_data[CONF_OPTIMIZATION_DISABLE_IDLE] = disable_idle
                new_options[CONF_OPTIMIZATION_DISABLE_IDLE] = disable_idle
                new_data[CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING] = (
                    battery_efficiency_learning_enabled
                )
                new_options[CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING] = (
                    battery_efficiency_learning_enabled
                )
                new_data[CONF_OPTIMIZATION_LOAD_ENTITY] = load_entity
                new_options[CONF_OPTIMIZATION_LOAD_ENTITY] = load_entity
                historical_ev_enabled = bool(user_input.get(CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA, False))
                new_data[CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA] = historical_ev_enabled
                new_options[CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA] = historical_ev_enabled
                new_data[CONF_OPTIMIZATION_EV_INTEGRATION] = ev_integration_enabled
                new_options[CONF_OPTIMIZATION_EV_INTEGRATION] = ev_integration_enabled
                new_data[CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY] = planned_ev_load_entity
                new_options[CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY] = planned_ev_load_entity
                new_data[CONF_AMBER_FORECAST_CONFIDENCE_ENABLED] = amber_forecast_confidence_enabled
                new_options[CONF_AMBER_FORECAST_CONFIDENCE_ENABLED] = amber_forecast_confidence_enabled
                new_data[CONF_PROFIT_MAX_ENABLED] = profit_max_enabled
                new_options[CONF_PROFIT_MAX_ENABLED] = profit_max_enabled
                new_data[CONF_COST_NEUTRAL_ENABLED] = cost_neutral_enabled
                new_options[CONF_COST_NEUTRAL_ENABLED] = cost_neutral_enabled
                new_data[CONF_CHARGE_BY_TIME_ENABLED] = charge_by_time_enabled
                new_options[CONF_CHARGE_BY_TIME_ENABLED] = charge_by_time_enabled
                new_data[CONF_CHARGE_BY_TIME_TARGET_TIME] = charge_by_time_target_time
                new_options[CONF_CHARGE_BY_TIME_TARGET_TIME] = charge_by_time_target_time
                new_data[CONF_CHARGE_BY_TIME_TARGET_SOC] = charge_by_time_target_soc
                new_options[CONF_CHARGE_BY_TIME_TARGET_SOC] = charge_by_time_target_soc
                new_data[CONF_PROFIT_MAX_TARGET_TIME] = charge_by_time_target_time
                new_options[CONF_PROFIT_MAX_TARGET_TIME] = charge_by_time_target_time
                new_data[CONF_PROFIT_MAX_TARGET_SOC] = charge_by_time_target_soc
                new_options[CONF_PROFIT_MAX_TARGET_SOC] = charge_by_time_target_soc
            else:
                # These sections have physical/site ownership and remain
                # configurable when HA's native optimizer is selected. The
                # legacy aggregated optimizer form used to silently discard
                # them outside the PowerSync optimizer branch.
                if CONF_HARDWARE_BACKUP_RESERVE in submitted_fields:
                    hardware_backup_reserve = (
                        user_input.get(
                            CONF_HARDWARE_BACKUP_RESERVE,
                            int(DEFAULT_OPTIMIZATION_BACKUP_RESERVE * 100),
                        )
                        / 100.0
                    )
                    new_data[CONF_HARDWARE_BACKUP_RESERVE] = (
                        hardware_backup_reserve
                    )
                    new_options[CONF_HARDWARE_BACKUP_RESERVE] = (
                        hardware_backup_reserve
                    )
                    new_options.pop("_user_backup_reserve", None)

                default_capacity_wh, default_charge_w, default_discharge_w = (
                    _default_optimizer_specs_for(battery_system)
                )
                if CONF_OPTIMIZATION_BATTERY_CAPACITY_WH in submitted_fields:
                    capacity_wh = _form_kwh_to_wh(
                        user_input.get(CONF_OPTIMIZATION_BATTERY_CAPACITY_WH),
                        default_capacity_wh / 1000,
                    )
                    new_data[CONF_OPTIMIZATION_BATTERY_CAPACITY_WH] = capacity_wh
                    new_options[CONF_OPTIMIZATION_BATTERY_CAPACITY_WH] = (
                        capacity_wh
                    )
                if CONF_OPTIMIZATION_MAX_CHARGE_W in submitted_fields:
                    charge_w = _form_kw_to_w(
                        user_input.get(CONF_OPTIMIZATION_MAX_CHARGE_W),
                        default_charge_w / 1000,
                    )
                    new_data[CONF_OPTIMIZATION_MAX_CHARGE_W] = charge_w
                    new_options[CONF_OPTIMIZATION_MAX_CHARGE_W] = charge_w
                if CONF_OPTIMIZATION_MAX_DISCHARGE_W in submitted_fields:
                    discharge_w = _form_kw_to_w(
                        user_input.get(CONF_OPTIMIZATION_MAX_DISCHARGE_W),
                        default_discharge_w / 1000,
                    )
                    new_data[CONF_OPTIMIZATION_MAX_DISCHARGE_W] = discharge_w
                    new_options[CONF_OPTIMIZATION_MAX_DISCHARGE_W] = discharge_w

                if CONF_OPTIMIZATION_MAX_GRID_EXPORT_W in submitted_fields:
                    max_grid_export_w = _form_optional_kw_to_w(
                        user_input.get(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W)
                    )
                    if max_grid_export_w is None:
                        new_data.pop(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W, None)
                        new_options.pop(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W, None)
                    else:
                        new_data[CONF_OPTIMIZATION_MAX_GRID_EXPORT_W] = (
                            max_grid_export_w
                        )
                        new_options[CONF_OPTIMIZATION_MAX_GRID_EXPORT_W] = (
                            max_grid_export_w
                        )
                if CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED in submitted_fields:
                    new_options[CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED] = (
                        user_input.get(CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED)
                        is True
                    )
                if CONF_OPTIMIZATION_MAX_GRID_IMPORT_W in submitted_fields:
                    max_grid_import_w = _form_optional_kw_to_w(
                    user_input.get(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W)
                )
                    if max_grid_import_w is None:
                        new_data.pop(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W, None)
                        new_options.pop(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W, None)
                    else:
                        new_data[CONF_OPTIMIZATION_MAX_GRID_IMPORT_W] = (
                            max_grid_import_w
                        )
                        new_options[CONF_OPTIMIZATION_MAX_GRID_IMPORT_W] = (
                            max_grid_import_w
                        )

            entry_data = self.hass.data.get(DOMAIN, {}).get(
                self.config_entry.entry_id
            )
            coordinator = (
                entry_data.get("optimization_coordinator")
                if isinstance(entry_data, dict)
                else None
            )

            # Decide — before persisting — whether anything STRUCTURAL changed.
            # Pure optimiser tunables are pushed into the running coordinator in
            # place (the same path the mobile app uses via set_settings), so the
            # change applies in well under a second. Structural changes —
            # provider, enable/disable, auto-apply toggle, monitoring mode, the
            # No Idle toggle, or the Neovolt surplus mode — still rebuild
            # the integration with a full reload.
            def _opt_changed(key: str, default: Any = None) -> bool:
                current = self._get_option(
                    key, self.config_entry.data.get(key, default)
                )
                updated = new_options.get(key, new_data.get(key, default))
                return current != updated

            structural_change = (
                coordinator is None
                or not hasattr(coordinator, "set_settings")
                or _opt_changed(CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_NATIVE)
                or _opt_changed(CONF_OPTIMIZATION_ENABLED, False)
                or _opt_changed(CONF_OPTIMIZATION_AUTO_APPLY_RESERVE, False)
                or _opt_changed(CONF_MONITORING_MODE, False)
                or _opt_changed(CONF_OPTIMIZATION_DISABLE_IDLE, False)
                # EV integration must reload: set_settings only flips the
                # load-overlay flag, it does NOT start/stop the EV coordinator
                # that schedules charging — that happens during setup/enable.
                or _opt_changed(CONF_OPTIMIZATION_EV_INTEGRATION, False)
                or _opt_changed(CONF_NEOVOLT_SURPLUS_BALANCER_MODE)
            )

            # Only skip the reload listener when this write actually changes
            # persisted state. HA does not fire the update listener for a
            # no-op write (e.g. resubmitting the options flow unchanged), so
            # an unconditional flag here would be left stuck and later
            # silently swallow the reload for the next genuine structural
            # change.
            persisted_changed = (
                new_data != dict(self.config_entry.data)
                or new_options != dict(self.config_entry.options)
            )
            monitoring_handoff = monitoring_mode and not previous_monitoring_mode
            if monitoring_handoff:
                try:
                    await async_prepare_monitoring_handoff(
                        self.hass, self.config_entry
                    )
                except Exception as err:
                    finish_monitoring_handoff(self.hass, self.config_entry)
                    _LOGGER.warning(
                        "Monitoring mode was not enabled because cleanup failed: %s",
                        err,
                    )
                    return self.async_abort(reason="monitoring_cleanup_failed")
            if isinstance(entry_data, dict) and persisted_changed:
                entry_data["_skip_reload"] = True
            try:
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data, options=new_options
                )
            finally:
                if monitoring_handoff:
                    finish_monitoring_handoff(self.hass, self.config_entry)

            if structural_change:
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(self.config_entry.entry_id)
                )
            elif optimization_provider == OPT_PROVIDER_POWERSYNC:
                all_live_settings = {
                    "auto_apply_reserve_enabled": auto_apply_reserve_enabled,
                    "backup_reserve": backup_reserve,
                    "hardware_backup_reserve": hardware_backup_reserve,
                    "battery_capacity_wh": capacity_wh,
                    "max_charge_w": charge_w,
                    "max_discharge_w": discharge_w,
                    "max_grid_export_w": max_grid_export_w,
                    "max_grid_import_limit_w": max_grid_import_w,
                    # Coordinator/mobile settings contract uses cents/kWh;
                    # 0 clears the cap.
                    "max_grid_charge_price": (
                        round(max_grid_charge_price * 100.0, 6)
                        if max_grid_charge_price is not None
                        else 0
                    ),
                    # Coordinator/mobile settings contract uses cents/kWh;
                    # persisted config remains normalized dollars/kWh.
                    "min_export_price": min_export_price * 100,
                    "backup_energy_wh": backup_energy_wh,
                    "backup_energy_max_power_w": backup_energy_max_power_w,
                    "backup_energy_start": backup_energy_start,
                    "backup_energy_end": backup_energy_end,
                    "grid_charge_soc_cap": grid_charge_soc_cap,
                    "allow_grid_charge": allow_grid_charge,
                    "grid_charge_blackout_windows": grid_charge_blackout_windows,
                    "cost_function": COST_FUNCTION_COST,
                    "amber_forecast_confidence_enabled": amber_forecast_confidence_enabled,
                    "profit_max_enabled": profit_max_enabled,
                    "cost_neutral_enabled": cost_neutral_enabled,
                    "daily_supply_charge": daily_supply_charge,
                    "cost_neutral_daily_target": cost_neutral_daily_target,
                    "charge_by_time_enabled": charge_by_time_enabled,
                    "charge_by_time_target_time": charge_by_time_target_time,
                    "charge_by_time_target_soc": charge_by_time_target_soc,
                    "spread_export_enabled": spread_export_enabled,
                    "spread_import_enabled": spread_import_enabled,
                    "disable_idle_enabled": disable_idle,
                    "battery_efficiency_learning_enabled": (
                        battery_efficiency_learning_enabled
                    ),
                    "use_historical_ev_data": historical_ev_enabled,
                    "ev_integration": ev_integration_enabled,
                    "load_entity": load_entity,
                    "planned_ev_load_entity": planned_ev_load_entity,
                }
                live_settings = submitted_live_settings(
                    all_live_settings,
                    getattr(
                        self,
                        "_optimization_submitted_fields",
                        set(user_input),
                    ),
                    {
                        "auto_apply_reserve_enabled": (
                            CONF_OPTIMIZATION_AUTO_APPLY_RESERVE
                        ),
                        "backup_reserve": CONF_OPTIMIZATION_BACKUP_RESERVE,
                        "hardware_backup_reserve": CONF_HARDWARE_BACKUP_RESERVE,
                        "battery_capacity_wh": CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                        "max_charge_w": CONF_OPTIMIZATION_MAX_CHARGE_W,
                        "max_discharge_w": CONF_OPTIMIZATION_MAX_DISCHARGE_W,
                        "max_grid_export_w": CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
                        "max_grid_import_limit_w": CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
                        "max_grid_charge_price": (
                            CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE
                        ),
                        "min_export_price": CONF_OPTIMIZATION_MIN_EXPORT_PRICE,
                        "backup_energy_wh": CONF_OPTIMIZATION_BACKUP_ENERGY_WH,
                        "backup_energy_max_power_w": (
                            CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W
                        ),
                        "backup_energy_start": CONF_OPTIMIZATION_BACKUP_ENERGY_START,
                        "backup_energy_end": CONF_OPTIMIZATION_BACKUP_ENERGY_END,
                        "grid_charge_soc_cap": CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP,
                        "allow_grid_charge": CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
                        "grid_charge_blackout_windows": (
                            CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS
                        ),
                        "amber_forecast_confidence_enabled": CONF_AMBER_FORECAST_CONFIDENCE_ENABLED,
                        "profit_max_enabled": CONF_PROFIT_MAX_ENABLED,
                        "cost_neutral_enabled": CONF_COST_NEUTRAL_ENABLED,
                        "daily_supply_charge": CONF_DAILY_SUPPLY_CHARGE,
                        "cost_neutral_daily_target": (
                            CONF_COST_NEUTRAL_DAILY_TARGET
                        ),
                        "charge_by_time_enabled": CONF_CHARGE_BY_TIME_ENABLED,
                        "charge_by_time_target_time": (
                            CONF_CHARGE_BY_TIME_TARGET_TIME
                        ),
                        "charge_by_time_target_soc": CONF_CHARGE_BY_TIME_TARGET_SOC,
                        "spread_export_enabled": (
                            CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED
                        ),
                        "spread_import_enabled": (
                            CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED
                        ),
                        "disable_idle_enabled": CONF_OPTIMIZATION_DISABLE_IDLE,
                        "battery_efficiency_learning_enabled": (
                            CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING
                        ),
                        "use_historical_ev_data": CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA,
                        "ev_integration": CONF_OPTIMIZATION_EV_INTEGRATION,
                        "load_entity": CONF_OPTIMIZATION_LOAD_ENTITY,
                        "planned_ev_load_entity": (
                            CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY
                        ),
                    },
                )
                try:
                    await coordinator.set_settings(live_settings)
                except Exception as err:  # never leave settings half-applied
                    _LOGGER.warning(
                        "Live optimiser settings apply failed (%s) — reloading entry",
                        err,
                    )
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(
                            self.config_entry.entry_id
                        )
                    )

            return self.async_create_entry(
                title="", data=dict(self.config_entry.options)
            )

        current_opt_provider = self.config_entry.data.get(
            CONF_OPTIMIZATION_PROVIDER, OPT_PROVIDER_NATIVE
        )
        current_optimization_enabled = self.config_entry.options.get(
            CONF_OPTIMIZATION_ENABLED,
            current_opt_provider == OPT_PROVIDER_POWERSYNC,
        )
        current_auto_apply_reserve = self._get_option(
            CONF_OPTIMIZATION_AUTO_APPLY_RESERVE,
            self.config_entry.data.get(CONF_OPTIMIZATION_AUTO_APPLY_RESERVE, False),
        )
        current_monitoring_mode = self._get_option(
            CONF_MONITORING_MODE,
            self.config_entry.data.get(CONF_MONITORING_MODE, False),
        )
        current_surplus_balancer_mode = self._get_option(
            CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
            self.config_entry.data.get(
                CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                DEFAULT_NEOVOLT_SURPLUS_BALANCER_MODE,
            ),
        )
        current_backup_reserve = self._get_option(
            CONF_OPTIMIZATION_BACKUP_RESERVE,
            self.config_entry.data.get(
                CONF_OPTIMIZATION_BACKUP_RESERVE,
                DEFAULT_OPTIMIZATION_BACKUP_RESERVE,
            ),
        )
        current_manual_reserve = self._get_option(
            CONF_OPTIMIZATION_MANUAL_RESERVE,
            self.config_entry.data.get(CONF_OPTIMIZATION_MANUAL_RESERVE),
        )
        if current_manual_reserve is not None and current_manual_reserve > 1:
            current_manual_reserve = current_manual_reserve / 100.0
        display_backup_reserve = (
            current_manual_reserve
            if current_auto_apply_reserve and current_manual_reserve is not None
            else current_backup_reserve
        )
        legacy_user_backup_reserve = self.config_entry.options.get(
            "_user_backup_reserve"
        )
        current_hardware_backup_reserve = (
            legacy_user_backup_reserve
            if legacy_user_backup_reserve is not None
            else self._get_option(
                CONF_HARDWARE_BACKUP_RESERVE,
                current_backup_reserve,
            )
        )
        default_capacity_wh, default_charge_w, default_discharge_w = (
            _default_optimizer_specs_for(battery_system)
        )
        current_capacity_kwh = _stored_wh_to_kwh(
            self._get_option(
                CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                self.config_entry.data.get(
                    CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                    default_capacity_wh,
                ),
            ),
            default_capacity_wh,
        )
        current_charge_kw = _stored_w_to_kw(
            self._get_option(
                CONF_OPTIMIZATION_MAX_CHARGE_W,
                self.config_entry.data.get(
                    CONF_OPTIMIZATION_MAX_CHARGE_W,
                    default_charge_w,
                ),
            ),
            default_charge_w,
        )
        current_discharge_kw = _stored_w_to_kw(
            self._get_option(
                CONF_OPTIMIZATION_MAX_DISCHARGE_W,
                self.config_entry.data.get(
                    CONF_OPTIMIZATION_MAX_DISCHARGE_W,
                    default_discharge_w,
                ),
            ),
            default_discharge_w,
        )
        current_max_grid_export_kw = _stored_optional_w_to_kw(
            self._get_option(
                CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
                self.config_entry.data.get(CONF_OPTIMIZATION_MAX_GRID_EXPORT_W),
            )
        )
        current_max_grid_import_kw = _stored_optional_w_to_kw(
            self._get_option(
                CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
                self.config_entry.data.get(CONF_OPTIMIZATION_MAX_GRID_IMPORT_W),
            )
        )
        current_allow_grid_charge = self._get_option(
            CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
            self.config_entry.data.get(CONF_OPTIMIZATION_ALLOW_GRID_CHARGE, True),
        )
        current_max_grid_charge_price = _stored_optional_price_to_cents(
            self._get_option(
                CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE,
                self.config_entry.data.get(CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE),
            )
        )
        current_min_export_price = _stored_normalized_price_to_cents(
            self._get_option(
                CONF_OPTIMIZATION_MIN_EXPORT_PRICE,
                self.config_entry.data.get(
                    CONF_OPTIMIZATION_MIN_EXPORT_PRICE,
                    DEFAULT_OPTIMIZATION_MIN_EXPORT_PRICE,
                ),
            )
        )
        if current_min_export_price is None:
            current_min_export_price = DEFAULT_OPTIMIZATION_MIN_EXPORT_PRICE * 100
        current_backup_energy_kwh = _stored_wh_to_kwh(
            self._get_option(
                CONF_OPTIMIZATION_BACKUP_ENERGY_WH,
                self.config_entry.data.get(
                    CONF_OPTIMIZATION_BACKUP_ENERGY_WH,
                    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_WH,
                ),
            ),
            DEFAULT_OPTIMIZATION_BACKUP_ENERGY_WH,
        )
        current_backup_energy_max_power_kw = _stored_w_to_kw(
            self._get_option(
                CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
                self.config_entry.data.get(
                    CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
                    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
                ),
            ),
            DEFAULT_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
        )
        current_backup_energy_start = str(
            self._get_option(
                CONF_OPTIMIZATION_BACKUP_ENERGY_START,
                self.config_entry.data.get(
                    CONF_OPTIMIZATION_BACKUP_ENERGY_START,
                    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_START,
                ),
            )
        )
        current_backup_energy_end = str(
            self._get_option(
                CONF_OPTIMIZATION_BACKUP_ENERGY_END,
                self.config_entry.data.get(
                    CONF_OPTIMIZATION_BACKUP_ENERGY_END,
                    DEFAULT_OPTIMIZATION_BACKUP_ENERGY_END,
                ),
            )
        )
        current_grid_charge_soc_cap = _stored_ratio_to_percent(
            self._get_option(
                CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP,
                self.config_entry.data.get(CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP, 1.0),
            ),
            1.0,
        )
        try:
            current_grid_charge_blackout_windows = normalize_grid_charge_blackout_windows(
                self._get_option(
                    CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS,
                    self.config_entry.data.get(
                        CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS,
                        [],
                    ),
                )
            )
        except ValueError:
            current_grid_charge_blackout_windows = []
        current_spread_export_enabled = self._get_option(
            CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED,
            self.config_entry.data.get(CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED, False),
        )
        current_spread_import_enabled = self._get_option(
            CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED,
            self.config_entry.data.get(CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED, False),
        )
        current_export_limit_enforced = (
            self._get_option(CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED, False) is True
        )
        export_limit_enforced_field = (
            {
                vol.Required(
                    CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED,
                    default=current_export_limit_enforced,
                ): BooleanSelector(),
            }
            if is_tesla
            and (
                current_export_limit_enforced
                or not self._powerwall_export_limit_detected(
                    current_max_grid_export_kw
                )
            )
            else {}
        )
        current_disable_idle = self._get_option(
            CONF_OPTIMIZATION_DISABLE_IDLE,
            self.config_entry.data.get(CONF_OPTIMIZATION_DISABLE_IDLE, False),
        )
        current_battery_efficiency_learning = self._get_option(
            CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING,
            self.config_entry.data.get(
                CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING,
                True,
            ),
        )
        current_ev_integration_enabled = self._get_option(
            CONF_OPTIMIZATION_EV_INTEGRATION,
            self.config_entry.data.get(CONF_OPTIMIZATION_EV_INTEGRATION, False),
        )
        current_load_entity = _normalize_optional_entity(
            self._get_option(
                CONF_OPTIMIZATION_LOAD_ENTITY,
                self.config_entry.data.get(CONF_OPTIMIZATION_LOAD_ENTITY),
            )
        )
        current_planned_ev_load_entity = _normalize_optional_entity(
            self._get_option(
                CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY,
                self.config_entry.data.get(CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY),
            )
        )
        current_amber_forecast_confidence = self._get_option(CONF_AMBER_FORECAST_CONFIDENCE_ENABLED, DEFAULT_AMBER_FORECAST_CONFIDENCE_ENABLED) is True
        current_profit_max_enabled = self._get_option(
            CONF_PROFIT_MAX_ENABLED,
            self.config_entry.data.get(CONF_PROFIT_MAX_ENABLED, False),
        )
        current_cost_neutral_enabled = self._get_option(
            CONF_COST_NEUTRAL_ENABLED,
            self.config_entry.data.get(CONF_COST_NEUTRAL_ENABLED, False),
        )
        current_daily_supply_charge = max(
            0.0,
            float(
                self._get_option(
                    CONF_DAILY_SUPPLY_CHARGE,
                    self.config_entry.data.get(CONF_DAILY_SUPPLY_CHARGE, 0.0),
                )
                or 0.0
            ),
        )
        _target_ok, current_cost_neutral_daily_target = (
            parse_cost_neutral_daily_target(
                self._get_option(
                    CONF_COST_NEUTRAL_DAILY_TARGET,
                    self.config_entry.data.get(CONF_COST_NEUTRAL_DAILY_TARGET),
                )
            )
        )
        if current_cost_neutral_enabled:
            current_profit_max_enabled = False
        current_charge_by_time_enabled = self._get_option(
            CONF_CHARGE_BY_TIME_ENABLED,
            self.config_entry.data.get(
                CONF_CHARGE_BY_TIME_ENABLED,
                bool(current_profit_max_enabled),
            ),
        )
        current_charge_by_time_target_time = self._get_option(
            CONF_CHARGE_BY_TIME_TARGET_TIME,
            self.config_entry.data.get(
                CONF_CHARGE_BY_TIME_TARGET_TIME,
                self.config_entry.data.get(
                    CONF_PROFIT_MAX_TARGET_TIME,
                    DEFAULT_CHARGE_BY_TIME_TARGET_TIME,
                ),
            ),
        )
        current_charge_by_time_target_soc = _stored_ratio_to_percent(
            self._get_option(
                CONF_CHARGE_BY_TIME_TARGET_SOC,
                self.config_entry.data.get(
                    CONF_CHARGE_BY_TIME_TARGET_SOC,
                    self.config_entry.data.get(
                        CONF_PROFIT_MAX_TARGET_SOC,
                        DEFAULT_CHARGE_BY_TIME_TARGET_SOC,
                    ),
                ),
            ),
            DEFAULT_CHARGE_BY_TIME_TARGET_SOC,
        )
        current_ai_provider = str(
            self._get_option(
                CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER,
                self.config_entry.data.get(
                    CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER,
                    DEFAULT_OPTIMIZATION_AI_SUMMARY_PROVIDER,
                ),
            )
        ).strip().lower()
        if current_ai_provider not in {"gemini", "grok", "openrouter", "openai", "chatgpt", "local_openai_compatible"}:
            current_ai_provider = DEFAULT_OPTIMIZATION_AI_SUMMARY_PROVIDER
        current_ai_key_configured = bool(
            str(
                self._get_option(
                    CONF_OPTIMIZATION_AI_SUMMARY_API_KEY,
                    self.config_entry.data.get(
                        CONF_OPTIMIZATION_AI_SUMMARY_API_KEY,
                        "",
                    ),
                )
                or ""
            ).strip()
        )
        if current_ai_provider == "chatgpt":
            current_ai_key_configured = False
            if self.config_entry.entry_id in self.hass.data.get(DOMAIN, {}):
                current_ai_key_configured = bool(
                    get_chatgpt_auth(self.hass, self.config_entry.entry_id).status().get("connected")
                )
        current_ai_openai_model = configured_openai_model(self.config_entry)
        current_ai_local_endpoint = str(self._get_option(CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT, self.config_entry.data.get(CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT, "")) or "")
        current_ai_local_model = str(self._get_option(CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL, self.config_entry.data.get(CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL, "")) or "")
        current_ai_openrouter_model = str(self._get_option(CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL, self.config_entry.data.get(CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL, "")) or "")
        current_ai_auto_refresh = bool(self._get_option(CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH, self.config_entry.data.get(CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH, False)))

        current_form_values: dict[str, Any] = {
            CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA: bool(self._get_option(CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA, False)),
            CONF_OPTIMIZATION_PROVIDER: current_opt_provider,
            CONF_OPTIMIZATION_ENABLED: bool(current_optimization_enabled),
            CONF_OPTIMIZATION_AUTO_APPLY_RESERVE: bool(
                current_auto_apply_reserve
            ),
            CONF_OPTIMIZATION_EV_INTEGRATION: bool(
                current_ev_integration_enabled
            ),
            CONF_MONITORING_MODE: bool(current_monitoring_mode),
            CONF_OPTIMIZATION_BACKUP_RESERVE: (
                int(display_backup_reserve * 100)
                if display_backup_reserve < 1
                else int(display_backup_reserve)
            ),
            CONF_HARDWARE_BACKUP_RESERVE: (
                int(current_hardware_backup_reserve * 100)
                if current_hardware_backup_reserve < 1
                else int(current_hardware_backup_reserve)
            ),
            CONF_OPTIMIZATION_BATTERY_CAPACITY_WH: current_capacity_kwh,
            CONF_OPTIMIZATION_MAX_CHARGE_W: current_charge_kw,
            CONF_OPTIMIZATION_MAX_DISCHARGE_W: current_discharge_kw,
            CONF_OPTIMIZATION_MAX_GRID_IMPORT_W: current_max_grid_import_kw,
            CONF_OPTIMIZATION_ALLOW_GRID_CHARGE: bool(
                current_allow_grid_charge
            ),
            CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE: (
                current_max_grid_charge_price
            ),
            CONF_OPTIMIZATION_MIN_EXPORT_PRICE: current_min_export_price,
            CONF_OPTIMIZATION_BACKUP_ENERGY_WH: current_backup_energy_kwh,
            CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W: (
                current_backup_energy_max_power_kw
            ),
            CONF_OPTIMIZATION_BACKUP_ENERGY_START: current_backup_energy_start,
            CONF_OPTIMIZATION_BACKUP_ENERGY_END: current_backup_energy_end,
            CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP: current_grid_charge_soc_cap,
            CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS: json.dumps(
                current_grid_charge_blackout_windows
            ),
            CONF_AMBER_FORECAST_CONFIDENCE_ENABLED: current_amber_forecast_confidence,
            CONF_PROFIT_MAX_ENABLED: bool(current_profit_max_enabled),
            CONF_COST_NEUTRAL_ENABLED: bool(current_cost_neutral_enabled),
            CONF_BATTERY_GOAL: battery_goal_from_flags(
                current_profit_max_enabled,
                current_cost_neutral_enabled,
            ),
            CONF_DAILY_SUPPLY_CHARGE: current_daily_supply_charge,
            CONF_COST_NEUTRAL_DAILY_TARGET: current_cost_neutral_daily_target,
            CONF_CHARGE_BY_TIME_ENABLED: bool(current_charge_by_time_enabled),
            CONF_CHARGE_BY_TIME_TARGET_TIME: current_charge_by_time_target_time,
            CONF_CHARGE_BY_TIME_TARGET_SOC: current_charge_by_time_target_soc,
            CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER: current_ai_provider,
            CONF_OPTIMIZATION_AI_SUMMARY_CLEAR_API_KEY: False,
            CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT: current_ai_local_endpoint,
            CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL: current_ai_local_model,
            CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_TIMEOUT: configured_local_timeout(self.config_entry),
            CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL: current_ai_openrouter_model,
            CONF_OPTIMIZATION_AI_SUMMARY_OPENAI_MODEL: current_ai_openai_model,
            CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH: current_ai_auto_refresh,
            CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH_INTERVAL: configured_auto_refresh_interval(self.config_entry),
        }
        if current_load_entity:
            current_form_values[CONF_OPTIMIZATION_LOAD_ENTITY] = current_load_entity
        if current_planned_ev_load_entity:
            current_form_values[CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY] = (
                current_planned_ev_load_entity
            )
        if current_max_grid_export_kw is not None:
            current_form_values[CONF_OPTIMIZATION_MAX_GRID_EXPORT_W] = (
                current_max_grid_export_kw
            )
        current_form_values[CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED] = (
            current_export_limit_enforced
        )
        if supports_spread:
            current_form_values[CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED] = bool(
                current_spread_export_enabled
            )
            current_form_values[CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED] = bool(
                current_spread_import_enabled
            )
        current_form_values[CONF_OPTIMIZATION_DISABLE_IDLE] = bool(
            current_disable_idle
        )
        current_form_values[CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING] = bool(
            current_battery_efficiency_learning
        )
        if battery_system == BATTERY_SYSTEM_NEOVOLT:
            current_form_values[CONF_NEOVOLT_SURPLUS_BALANCER_MODE] = (
                current_surplus_balancer_mode
            )

        opt_providers = _optimization_provider_options_for_battery(battery_system)
        schema_fields: dict[Any, Any] = {
            vol.Required(
                CONF_OPTIMIZATION_PROVIDER,
                default=current_opt_provider,
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in opt_providers.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Required(
                CONF_OPTIMIZATION_ENABLED,
                default=bool(current_optimization_enabled),
            ): BooleanSelector(),
            vol.Required(
                CONF_OPTIMIZATION_AUTO_APPLY_RESERVE,
                default=bool(current_auto_apply_reserve),
            ): BooleanSelector(),
            vol.Required(
                CONF_OPTIMIZATION_EV_INTEGRATION,
                default=bool(current_ev_integration_enabled),
            ): BooleanSelector(),
            vol.Required(CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA, default=bool(self._get_option(CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA, False))): BooleanSelector(),
            vol.Optional(
                CONF_OPTIMIZATION_LOAD_ENTITY,
                description=(
                    {"suggested_value": current_load_entity}
                    if current_load_entity
                    else None
                ),
            ): EntitySelector(EntitySelectorConfig(domain="sensor")),
            vol.Optional(
                CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY,
                description=(
                    {"suggested_value": current_planned_ev_load_entity}
                    if current_planned_ev_load_entity
                    else None
                ),
            ): EntitySelector(EntitySelectorConfig(domain="sensor")),
            vol.Required(
                CONF_MONITORING_MODE,
                default=bool(current_monitoring_mode),
            ): BooleanSelector(),
            vol.Required(
                CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER,
                default=current_ai_provider,
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value="gemini", label="Gemini"),
                    SelectOptionDict(value="grok", label="Grok"),
                    SelectOptionDict(value="openrouter", label="OpenRouter"),
                    SelectOptionDict(value="openai", label="OpenAI (API key)"),
                    SelectOptionDict(value="chatgpt", label="ChatGPT (subscription)"),
                    SelectOptionDict(value="local_openai_compatible", label="Local OpenAI-compatible (Open WebUI)"),
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                CONF_OPTIMIZATION_AI_SUMMARY_API_KEY,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Optional(
                CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT,
                description={"suggested_value": current_ai_local_endpoint} if current_ai_local_endpoint else None,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL,
                description={"suggested_value": current_ai_local_model} if current_ai_local_model else None,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_TIMEOUT,
                default=configured_local_timeout(self.config_entry),
            ): NumberSelector(NumberSelectorConfig(min=30, max=600, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="s")),
            vol.Optional(
                CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL,
                description={"suggested_value": current_ai_openrouter_model} if current_ai_openrouter_model else None,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_OPTIMIZATION_AI_SUMMARY_OPENAI_MODEL,
                default=current_ai_openai_model,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Required(
                CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH,
                default=current_ai_auto_refresh,
            ): BooleanSelector(),
            vol.Optional(
                CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH_INTERVAL,
                default=configured_auto_refresh_interval(self.config_entry),
            ): NumberSelector(NumberSelectorConfig(min=5, max=1440, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="min")),
            vol.Required(
                CONF_OPTIMIZATION_AI_SUMMARY_CLEAR_API_KEY,
                default=False,
            ): BooleanSelector(),
        }
        if is_tesla:
            current_discharge_buy, current_discharge_sell = (
                configured_force_discharge_prices(self.config_entry.data)
            )
            current_form_values.update({
                CONF_TESLA_FORCE_DISCHARGE_BUY_PRICE: current_discharge_buy,
                CONF_TESLA_FORCE_DISCHARGE_SELL_PRICE: current_discharge_sell,
            })
            schema_fields.update({
                vol.Required(
                    CONF_TESLA_FORCE_DISCHARGE_BUY_PRICE,
                    default=current_discharge_buy,
                ): NumberSelector(NumberSelectorConfig(
                    min=0, max=99, step=0.01,
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Required(
                    CONF_TESLA_FORCE_DISCHARGE_SELL_PRICE,
                    default=current_discharge_sell,
                ): NumberSelector(NumberSelectorConfig(
                    min=0.01, max=99, step=0.01,
                    mode=NumberSelectorMode.BOX,
                )),
            })
        if battery_system == BATTERY_SYSTEM_NEOVOLT:
            schema_fields[
                vol.Required(
                    CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
                    default=current_surplus_balancer_mode,
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=mode, label=mode.title())
                        for mode in NEOVOLT_SURPLUS_BALANCER_MODES
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        schema_fields.update(
            {
                vol.Required(
                    CONF_OPTIMIZATION_BACKUP_RESERVE,
                    default=int(display_backup_reserve * 100)
                    if display_backup_reserve < 1
                    else int(display_backup_reserve),
                ): NumberSelector(NumberSelectorConfig(
                    min=0, max=100, step=1, unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )),
                vol.Required(
                    CONF_HARDWARE_BACKUP_RESERVE,
                    default=int(current_hardware_backup_reserve * 100)
                    if current_hardware_backup_reserve < 1
                    else int(current_hardware_backup_reserve),
                ): NumberSelector(NumberSelectorConfig(
                    min=0, max=100, step=1, unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )),
                vol.Required(
                    CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                    default=current_capacity_kwh,
                ): NumberSelector(NumberSelectorConfig(
                    min=1, max=200, step=0.1, unit_of_measurement="kWh",
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Required(
                    CONF_OPTIMIZATION_MAX_CHARGE_W,
                    default=current_charge_kw,
                ): NumberSelector(NumberSelectorConfig(
                    min=0.1, max=50, step=0.1, unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Required(
                    CONF_OPTIMIZATION_MAX_DISCHARGE_W,
                    default=current_discharge_kw,
                ): NumberSelector(NumberSelectorConfig(
                    min=0.1, max=50, step=0.1, unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Optional(
                    CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
                    description=(
                        {"suggested_value": current_max_grid_export_kw}
                        if current_max_grid_export_kw is not None
                        else None
                    ),
                ): NumberSelector(NumberSelectorConfig(
                    min=0, max=100, step=0.1, unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )),
                **export_limit_enforced_field,
                vol.Optional(
                        CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
                        description=(
                            {"suggested_value": current_max_grid_import_kw}
                            if current_max_grid_import_kw is not None
                            else None
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                    min=0, max=100, step=0.1, unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Required(
                    CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
                    default=bool(current_allow_grid_charge),
                ): BooleanSelector(),
                vol.Required(
                    CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE,
                    default=current_max_grid_charge_price,
                ): NumberSelector(NumberSelectorConfig(
                    min=0, max=5000, step=0.1, unit_of_measurement="c/kWh",
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Required(
                    CONF_OPTIMIZATION_MIN_EXPORT_PRICE,
                    default=current_min_export_price,
                ): NumberSelector(NumberSelectorConfig(
                    min=0, max=500, step=0.1, unit_of_measurement="c/kWh",
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Optional(
                    CONF_OPTIMIZATION_BACKUP_ENERGY_WH,
                    default=current_backup_energy_kwh,
                ): NumberSelector(NumberSelectorConfig(
                    min=0, max=200, step=0.1, unit_of_measurement="kWh",
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Optional(
                    CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
                    default=current_backup_energy_max_power_kw,
                ): NumberSelector(NumberSelectorConfig(
                    min=0.1, max=50, step=0.1, unit_of_measurement="kW",
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Optional(
                    CONF_OPTIMIZATION_BACKUP_ENERGY_START,
                    default=current_backup_energy_start,
                ): TimeSelector(),
                vol.Optional(
                    CONF_OPTIMIZATION_BACKUP_ENERGY_END,
                    default=current_backup_energy_end,
                ): TimeSelector(),
                vol.Required(
                    CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP,
                    default=current_grid_charge_soc_cap,
                ): NumberSelector(NumberSelectorConfig(
                    min=0, max=100, step=1, unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )),
                vol.Optional(
                    CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS,
                    default=json.dumps(current_grid_charge_blackout_windows),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            }
        )
        if supports_spread:
            schema_fields.update({
                vol.Required(
                    CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED,
                    default=bool(current_spread_export_enabled),
                ): BooleanSelector(),
                vol.Required(
                    CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED,
                    default=bool(current_spread_import_enabled),
                ): BooleanSelector(),
            })
        schema_fields[
            vol.Required(
                CONF_OPTIMIZATION_DISABLE_IDLE,
                default=bool(current_disable_idle),
            )
        ] = BooleanSelector()
        schema_fields[
            vol.Required(
                CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING,
                default=bool(current_battery_efficiency_learning),
            )
        ] = BooleanSelector()
        schema_fields.update(
            {
                vol.Required(
                    CONF_BATTERY_GOAL,
                    default=battery_goal_from_flags(
                        current_profit_max_enabled,
                        current_cost_neutral_enabled,
                    ),
                ): _battery_goal_selector(),
                vol.Required(
                    CONF_DAILY_SUPPLY_CHARGE,
                    default=current_daily_supply_charge,
                ): NumberSelector(NumberSelectorConfig(
                    min=0.0,
                    max=500.0,
                    step=0.01,
                    unit_of_measurement=self._selector_unit("daily"),
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Optional(
                    CONF_COST_NEUTRAL_DAILY_TARGET,
                    description=(
                        {"suggested_value": current_cost_neutral_daily_target}
                        if current_cost_neutral_daily_target is not None
                        else {}
                    ),
                ): NumberSelector(NumberSelectorConfig(
                    min=0.0,
                    max=COST_NEUTRAL_DAILY_TARGET_MAX,
                    step=0.01,
                    unit_of_measurement=self._selector_unit("daily"),
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Required(
                    CONF_CHARGE_BY_TIME_ENABLED,
                    default=bool(current_charge_by_time_enabled),
                ): BooleanSelector(),
                vol.Required(
                    CONF_CHARGE_BY_TIME_TARGET_TIME,
                    default=current_charge_by_time_target_time,
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Required(
                    CONF_CHARGE_BY_TIME_TARGET_SOC,
                    default=current_charge_by_time_target_soc,
                ): NumberSelector(NumberSelectorConfig(
                    min=0, max=100, step=1, unit_of_measurement="%",
                    mode=NumberSelectorMode.SLIDER,
                )),
            }
        )

        if self._get_option(CONF_ELECTRICITY_PROVIDER, "amber") == "amber":
            schema_fields[vol.Optional(CONF_AMBER_FORECAST_CONFIDENCE_ENABLED, default=current_amber_forecast_confidence)] = BooleanSelector()

        section_fields = {
            "core_goals": {
                CONF_OPTIMIZATION_PROVIDER,
                CONF_OPTIMIZATION_ENABLED,
                CONF_BATTERY_GOAL,
                CONF_DAILY_SUPPLY_CHARGE,
                CONF_COST_NEUTRAL_DAILY_TARGET,
                CONF_CHARGE_BY_TIME_ENABLED,
                CONF_CHARGE_BY_TIME_TARGET_TIME,
                CONF_CHARGE_BY_TIME_TARGET_SOC,
            },
            "reserve_controls": {
                CONF_OPTIMIZATION_BACKUP_RESERVE,
                CONF_OPTIMIZATION_AUTO_APPLY_RESERVE,
                CONF_HARDWARE_BACKUP_RESERVE,
            },
            "battery_forecast_inputs": {
                CONF_OPTIMIZATION_USE_HISTORICAL_EV_DATA,
                CONF_AMBER_FORECAST_CONFIDENCE_ENABLED,
                CONF_OPTIMIZATION_BATTERY_CAPACITY_WH,
                CONF_OPTIMIZATION_MAX_CHARGE_W,
                CONF_OPTIMIZATION_MAX_DISCHARGE_W,
                CONF_OPTIMIZATION_BATTERY_EFFICIENCY_LEARNING,
                CONF_OPTIMIZATION_LOAD_ENTITY,
                CONF_OPTIMIZATION_EV_INTEGRATION,
                CONF_OPTIMIZATION_PLANNED_EV_LOAD_ENTITY,
            },
            "backup_v2x": {
                CONF_OPTIMIZATION_BACKUP_ENERGY_WH,
                CONF_OPTIMIZATION_BACKUP_ENERGY_MAX_POWER_W,
                CONF_OPTIMIZATION_BACKUP_ENERGY_START,
                CONF_OPTIMIZATION_BACKUP_ENERGY_END,
            },
            "grid_charging": {
                CONF_OPTIMIZATION_ALLOW_GRID_CHARGE,
                CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE,
                CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP,
                CONF_OPTIMIZATION_GRID_CHARGE_BLACKOUT_WINDOWS,
            },
            "battery_export": {
                CONF_OPTIMIZATION_MIN_EXPORT_PRICE,
            },
            "site_dispatch": {
                CONF_OPTIMIZATION_MAX_GRID_EXPORT_W,
                CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED,
                CONF_OPTIMIZATION_MAX_GRID_IMPORT_W,
                CONF_TESLA_FORCE_DISCHARGE_BUY_PRICE,
                CONF_TESLA_FORCE_DISCHARGE_SELL_PRICE,
                CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED,
                CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED,
                CONF_OPTIMIZATION_DISABLE_IDLE,
                CONF_MONITORING_MODE,
                CONF_NEOVOLT_SURPLUS_BALANCER_MODE,
            },
            "ai_explanations": {
                CONF_OPTIMIZATION_AI_SUMMARY_PROVIDER,
                CONF_OPTIMIZATION_AI_SUMMARY_API_KEY,
                CONF_OPTIMIZATION_AI_SUMMARY_CLEAR_API_KEY,
                CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_ENDPOINT,
                CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_MODEL,
                CONF_OPTIMIZATION_AI_SUMMARY_LOCAL_TIMEOUT,
                CONF_OPTIMIZATION_AI_SUMMARY_OPENROUTER_MODEL,
                CONF_OPTIMIZATION_AI_SUMMARY_OPENAI_MODEL,
                CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH,
                CONF_OPTIMIZATION_AI_SUMMARY_AUTO_REFRESH_INTERVAL,
            },
        }
        grouped_schema: dict[Any, Any] = {}
        visible_fields: set[str] = set()
        for section_name, allowed_fields in section_fields.items():
            section_schema = {
                marker: selector
                for marker, selector in schema_fields.items()
                if marker.schema in allowed_fields
            }
            if section_schema:
                visible_fields.update(marker.schema for marker in section_schema)
                grouped_schema[vol.Required(section_name)] = section(
                    vol.Schema(section_schema),
                    {"collapsed": section_name != "core_goals"},
                )
        self._optimization_form_values = current_form_values
        self._optimization_visible_fields = visible_fields

        from .licensing.presentation import optimizer_settings_description
        from .licensing.runtime import DATA_KEY as _LICENSE_MANAGER_KEY

        license_manager = self.hass.data.get(_LICENSE_MANAGER_KEY)
        license_status = (
            license_manager.status(self.config_entry.entry_id)
            if license_manager else None
        )
        live_coordinator = (
            license_manager.coordinators.get(self.config_entry.entry_id)
            if license_manager else None
        )
        return self.async_show_form(
            step_id=form_step_id,
            data_schema=vol.Schema(grouped_schema),
            errors=errors,
            description_placeholders={
                "optimizer_runtime_status": optimizer_settings_description(
                    license_status,
                    enabled=bool(
                        current_optimization_enabled
                        and current_opt_provider == OPT_PROVIDER_POWERSYNC
                    ),
                    running=bool(
                        live_coordinator
                        and getattr(live_coordinator, "_enabled", False)
                        and license_status
                        and license_status.get("can_optimize")
                    ),
                    monitoring=bool(
                        self.config_entry.options.get(
                            CONF_MONITORING_MODE,
                            self.config_entry.data.get(CONF_MONITORING_MODE, False),
                        )
                    ),
                ),
                "ai_summary_key_status": (
                    "Configured" if current_ai_key_configured else "Not configured"
                ),
            },
        )

    def _powerwall_export_limit_detected(self, configured_kw: float | None) -> bool:
        """Return True if the Powerwall's own limit already covers the setting."""
        coordinator = (
            self.hass.data.get(DOMAIN, {})
            .get(self.config_entry.entry_id, {})
            .get("optimization_coordinator")
        )
        return powerwall_limit_covers(coordinator, configured_kw) is not None

    async def async_step_solar_accounting(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Account for an explicitly separate PV source without enabling controls."""
        from .site_solar import configuration_error, source_identity, checkpoint_solar
        errors = {}
        if user_input is not None:
            saved = {
                CONF_ADDITIONAL_SOLAR_ENABLED: user_input.get(CONF_ADDITIONAL_SOLAR_ENABLED, False),
                CONF_ADDITIONAL_SOLAR_POWER_ENTITY: user_input.get(CONF_ADDITIONAL_SOLAR_POWER_ENTITY, ""),
                CONF_ADDITIONAL_SOLAR_LOAD_BASIS: user_input.get(CONF_ADDITIONAL_SOLAR_LOAD_BASIS, "measured"),
                CONF_ADDITIONAL_SOLAR_SOURCE_IDENTITY: None,
            }
            if saved[CONF_ADDITIONAL_SOLAR_ENABLED]:
                from homeassistant.helpers import entity_registry as er
                source = er.async_get(self.hass).async_get(saved[CONF_ADDITIONAL_SOLAR_POWER_ENTITY])
                error = configuration_error(
                    {**self.config_entry.data, **self.config_entry.options, **saved,
                     "battery_system": self._effective_battery_system()}, source)
                if error:
                    errors["base"] = error
                else:
                    saved[CONF_ADDITIONAL_SOLAR_SOURCE_IDENTITY] = source_identity(source)
            if not errors:
                if (saved[CONF_ADDITIONAL_SOLAR_ENABLED] or self._get_option(
                    CONF_ADDITIONAL_SOLAR_ENABLED, False)) and any(
                    self._get_option(key) != value for key, value in saved.items()
                ):
                    await checkpoint_solar(self.hass, self.config_entry, force=True)
                return self._save_and_finish(saved)
        return self.async_show_form(
            step_id="solar_accounting",
            data_schema=vol.Schema({
                vol.Optional(CONF_ADDITIONAL_SOLAR_ENABLED, default=self._get_option(
                    CONF_ADDITIONAL_SOLAR_ENABLED, False)): BooleanSelector(),
                vol.Optional(CONF_ADDITIONAL_SOLAR_POWER_ENTITY, description={
                    "suggested_value": self._get_option(CONF_ADDITIONAL_SOLAR_POWER_ENTITY, "")
                }): EntitySelector(EntitySelectorConfig(domain="sensor")),
                vol.Optional(CONF_ADDITIONAL_SOLAR_LOAD_BASIS, default=self._get_option(
                    CONF_ADDITIONAL_SOLAR_LOAD_BASIS, "measured")): SelectSelector(
                        SelectSelectorConfig(options=[
                            SelectOptionDict(value="measured", label="Keep measured Home Load"),
                            SelectOptionDict(value="balance", label="Calculate Home Load from site power balance"),
                        ], mode=SelectSelectorMode.DROPDOWN)),
            }),
            errors=errors,
        )

    async def async_step_inverter(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: configure AC-coupled inverter for curtailment."""
        self._from_menu = True
        return await self.async_step_inverter_brand(user_input)

    async def async_step_curtailment(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: curtailment settings only."""
        self._from_menu = True
        return await self.async_step_curtailment_options(user_input)

    async def async_step_demand_charges(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: demand charge settings only."""
        self._from_menu = True
        return await self.async_step_demand_charge_options(user_input)

    async def async_step_weather(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Menu handler: weather settings only."""
        self._from_menu = True
        return await self.async_step_weather_options(user_input)

    async def async_step_init_tesla(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1 for Tesla users: select electricity provider and Tesla API providers."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Store provider selections
            self._provider = user_input.get(CONF_ELECTRICITY_PROVIDER, "amber")
            self._tesla_provider = user_input.get(
                CONF_TESLA_API_PROVIDER, TESLA_PROVIDER_TESLEMETRY
            )

            # Tesla EV provider — independent from energy provider
            ev_choice = user_input.get(
                CONF_TESLA_EV_API_PROVIDER, TESLA_EV_API_PROVIDER_NONE
            )
            self._tesla_ev_provider_choice = ev_choice
            detected = _detect_tesla_ev_integrations(self.hass)
            if (
                ev_choice == TESLA_EV_API_PROVIDER_FLEET_API
                and not detected["tesla_fleet"]
            ):
                errors[CONF_TESLA_EV_API_PROVIDER] = "tesla_fleet_not_installed"
            elif (
                ev_choice == TESLA_EV_API_PROVIDER_TESLEMETRY
                and not detected["teslemetry"]
                and not self.config_entry.data.get(CONF_TESLA_EV_TELEMETRY_TOKEN)
            ):
                # No detected integration AND no stored EV-specific token —
                # need the user to enter one. Stash the partial selection
                # before routing to the token step.
                self._pending_init_tesla_input = dict(user_input)
                return await self.async_step_options_tesla_ev_token()

            current_tesla_provider = self.config_entry.data.get(
                CONF_TESLA_API_PROVIDER, TESLA_PROVIDER_TESLEMETRY
            )

            if not errors:
                # Persist the EV provider choice now (before any sub-step
                # branches), since it doesn't depend on the energy provider.
                new_data = dict(self.config_entry.data)
                new_data[CONF_TESLA_EV_API_PROVIDER] = ev_choice
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )

                # If user picked PowerSync, route to the token entry step.
                # The step itself accepts an empty submission to keep the current
                # token if it's already a valid psync_ token.
                if self._tesla_provider == TESLA_PROVIDER_POWERSYNC:
                    return await self.async_step_powersync_token()

                # Same for Teslemetry — always show the token step so the user can
                # optionally rotate it. Empty submission keeps the current token.
                if self._tesla_provider == TESLA_PROVIDER_TESLEMETRY:
                    return await self.async_step_teslemetry_token()

                # Fleet API — no token entry needed
                new_data = dict(self.config_entry.data)
                if self._tesla_provider != current_tesla_provider:
                    new_data[CONF_TESLA_API_PROVIDER] = self._tesla_provider
                new_data[CONF_TESLA_EV_API_PROVIDER] = ev_choice

                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )

                # Route to provider-specific step
                if self._provider == "amber":
                    return await self.async_step_amber_options()
                elif self._provider == "flow_power":
                    return await self.async_step_flow_power_options()
                elif self._provider in CUSTOM_TOU_PROVIDER_OPTIONS:
                    return await self._async_route_custom_tou_options(self._provider)
                elif self._provider == "localvolts":
                    return await self.async_step_localvolts_options()
                elif self._provider == tesla_electric.PROVIDER:
                    return await self.async_step_tesla_electric_options()
                elif self._provider == "octopus":
                    return await self.async_step_octopus_options()
                elif self._provider == "epex":
                    return await self.async_step_epex_options()
                elif self._provider == "nz":
                    return await self.async_step_nz_options()

        current_provider = self._get_option(CONF_ELECTRICITY_PROVIDER, "amber")
        current_tesla_provider = self.config_entry.data.get(
            CONF_TESLA_API_PROVIDER, TESLA_PROVIDER_TESLEMETRY
        )
        current_ev_provider = self.config_entry.data.get(
            CONF_TESLA_EV_API_PROVIDER, TESLA_EV_API_PROVIDER_NONE
        )

        # Build Tesla provider choices
        tesla_providers = {
            TESLA_PROVIDER_POWERSYNC: "PowerSync (Free - sign in with Tesla, recommended)",
            TESLA_PROVIDER_FLEET_API: "Tesla Fleet API (Free - requires Tesla Fleet integration)",
            TESLA_PROVIDER_TESLEMETRY: "Teslemetry (~$4/month)",
        }

        # Tesla EV provider choices (with detection annotations)
        tesla_ev_providers = _build_tesla_ev_provider_choices(self.hass)

        return self.async_show_form(
            step_id="init_tesla",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ELECTRICITY_PROVIDER,
                        default=current_provider,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in ELECTRICITY_PROVIDERS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Required(
                        CONF_TESLA_API_PROVIDER,
                        default=current_tesla_provider,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in tesla_providers.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Required(
                        CONF_TESLA_EV_API_PROVIDER,
                        default=current_ev_provider,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in tesla_ev_providers.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                }
            ),
            errors=errors,
        )

    async def async_step_options_tesla_ev_token(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Collect a Teslemetry token for vehicle commands (options flow)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input.get(CONF_TESLA_EV_TELEMETRY_TOKEN, "").strip()
            if token:
                validation_result = await validate_teslemetry_token(self.hass, token)
                if validation_result["success"]:
                    new_data = dict(self.config_entry.data)
                    new_data[CONF_TESLA_EV_API_PROVIDER] = (
                        TESLA_EV_API_PROVIDER_TESLEMETRY
                    )
                    new_data[CONF_TESLA_EV_TELEMETRY_TOKEN] = token
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=new_data
                    )
                    # Resume the original init step now that the token is saved
                    pending = getattr(self, "_pending_init_tesla_input", None)
                    if pending is not None:
                        self._pending_init_tesla_input = None
                        return await self.async_step_init_tesla(pending)
                    return await self.async_step_init_tesla()
                errors["base"] = validation_result.get("error", "unknown")
            else:
                errors["base"] = "no_token_provided"

        return self.async_show_form(
            step_id="options_tesla_ev_token",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_TESLA_EV_TELEMETRY_TOKEN): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "teslemetry_url": "https://teslemetry.com",
            },
        )

    async def async_step_init_sigenergy(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1 for Sigenergy users: Configure Modbus connection and DC curtailment.

        Supports both plain password (recommended) and pre-encoded pass_enc (advanced).
        """
        from .sigenergy_api import encode_sigenergy_password

        errors: dict[str, str] = {}

        if user_input is not None:
            # Validate Modbus host
            modbus_host = user_input.get(CONF_SIGENERGY_MODBUS_HOST, "").strip()
            if not modbus_host:
                errors["base"] = "modbus_host_required"
            else:
                # Store provider and Sigenergy settings
                self._provider = user_input.get(CONF_ELECTRICITY_PROVIDER, "amber")

                # Update config entry data with Sigenergy Modbus settings
                new_data = dict(self.config_entry.data)
                new_data[CONF_SIGENERGY_MODBUS_HOST] = modbus_host
                new_data[CONF_SIGENERGY_MODBUS_PORT] = user_input.get(
                    CONF_SIGENERGY_MODBUS_PORT, DEFAULT_SIGENERGY_MODBUS_PORT
                )
                new_data[CONF_SIGENERGY_MODBUS_SLAVE_ID] = user_input.get(
                    CONF_SIGENERGY_MODBUS_SLAVE_ID, DEFAULT_SIGENERGY_MODBUS_SLAVE_ID
                )
                new_data[CONF_SIGENERGY_DC_CURTAILMENT_ENABLED] = user_input.get(
                    CONF_SIGENERGY_DC_CURTAILMENT_ENABLED, False
                )
                export_limit = user_input.get(CONF_SIGENERGY_EXPORT_LIMIT_KW)
                if export_limit is not None:
                    new_data[CONF_SIGENERGY_EXPORT_LIMIT_KW] = export_limit
                elif CONF_SIGENERGY_EXPORT_LIMIT_KW in new_data:
                    del new_data[CONF_SIGENERGY_EXPORT_LIMIT_KW]

                # Update Sigenergy Cloud API credentials if provided
                sigen_username = user_input.get(CONF_SIGENERGY_USERNAME, "").strip()
                sigen_password = user_input.get(CONF_SIGENERGY_PASSWORD, "").strip()
                sigen_pass_enc = user_input.get(CONF_SIGENERGY_PASS_ENC, "").strip()
                sigen_device_id = user_input.get(CONF_SIGENERGY_DEVICE_ID, "").strip()
                sigen_cloud_region = user_input.get(
                    CONF_SIGENERGY_CLOUD_REGION,
                    DEFAULT_SIGENERGY_CLOUD_REGION,
                )
                sigen_station_id = user_input.get(CONF_SIGENERGY_STATION_ID, "").strip()

                # Determine final pass_enc: explicit pass_enc > encoded password
                if sigen_pass_enc:
                    final_pass_enc = sigen_pass_enc
                elif sigen_password:
                    final_pass_enc = encode_sigenergy_password(sigen_password)
                else:
                    final_pass_enc = ""

                if sigen_username:
                    new_data[CONF_SIGENERGY_USERNAME] = sigen_username
                if final_pass_enc:
                    new_data[CONF_SIGENERGY_PASS_ENC] = final_pass_enc
                if sigen_device_id:
                    new_data[CONF_SIGENERGY_DEVICE_ID] = sigen_device_id
                previous_cloud_region = new_data.get(
                    CONF_SIGENERGY_CLOUD_REGION,
                    DEFAULT_SIGENERGY_CLOUD_REGION,
                )
                new_data[CONF_SIGENERGY_CLOUD_REGION] = sigen_cloud_region
                if previous_cloud_region != sigen_cloud_region:
                    new_data.pop(CONF_SIGENERGY_ACCESS_TOKEN, None)
                    new_data.pop(CONF_SIGENERGY_REFRESH_TOKEN, None)
                    new_data.pop(CONF_SIGENERGY_TOKEN_EXPIRES_AT, None)
                if sigen_station_id:
                    previous_station_id = new_data.get(CONF_SIGENERGY_STATION_ID)
                    new_data[CONF_SIGENERGY_STATION_ID] = sigen_station_id
                    if previous_station_id != sigen_station_id:
                        new_data.pop(CONF_SIGENERGY_TARIFF_STATION_ID, None)
                        new_data.pop(CONF_SIGENERGY_TARIFF_STATION_SOURCE_ID, None)

                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )

                # Route to provider-specific step
                if self._provider == "amber":
                    return await self.async_step_amber_options()
                elif self._provider == "flow_power":
                    return await self.async_step_flow_power_options()
                elif self._provider in CUSTOM_TOU_PROVIDER_OPTIONS:
                    return await self._async_route_custom_tou_options(self._provider)
                elif self._provider == "octopus":
                    return await self.async_step_octopus_options()
                elif self._provider == "epex":
                    return await self.async_step_epex_options()
                elif self._provider == "nz":
                    return await self.async_step_nz_options()

        current_provider = self._get_option(CONF_ELECTRICITY_PROVIDER, "amber")
        current_modbus_host = self._get_option(CONF_SIGENERGY_MODBUS_HOST, "")
        current_modbus_port = self._get_option(
            CONF_SIGENERGY_MODBUS_PORT, DEFAULT_SIGENERGY_MODBUS_PORT
        )
        current_modbus_slave_id = self._get_option(
            CONF_SIGENERGY_MODBUS_SLAVE_ID, DEFAULT_SIGENERGY_MODBUS_SLAVE_ID
        )
        current_dc_curtailment = self._get_option(
            CONF_SIGENERGY_DC_CURTAILMENT_ENABLED, False
        )
        current_export_limit = self.config_entry.data.get(
            CONF_SIGENERGY_EXPORT_LIMIT_KW
        )
        # Get current Sigenergy Cloud credentials (for display, show empty if not set)
        current_sigen_username = self.config_entry.data.get(CONF_SIGENERGY_USERNAME, "")
        current_sigen_device_id = self.config_entry.data.get(
            CONF_SIGENERGY_DEVICE_ID, ""
        )
        current_sigen_cloud_region = self.config_entry.data.get(
            CONF_SIGENERGY_CLOUD_REGION, DEFAULT_SIGENERGY_CLOUD_REGION
        )
        current_sigen_station_id = self.config_entry.data.get(
            CONF_SIGENERGY_STATION_ID, ""
        )
        # Don't show current password for security - user must re-enter if changing

        return self.async_show_form(
            step_id="init_sigenergy",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ELECTRICITY_PROVIDER,
                        default=current_provider,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in ELECTRICITY_PROVIDERS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Required(
                        CONF_SIGENERGY_MODBUS_HOST,
                        default=current_modbus_host,
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SIGENERGY_MODBUS_PORT,
                        default=current_modbus_port,
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_SIGENERGY_MODBUS_SLAVE_ID,
                        default=current_modbus_slave_id,
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=247, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_SIGENERGY_DC_CURTAILMENT_ENABLED,
                        default=current_dc_curtailment,
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_SIGENERGY_EXPORT_LIMIT_KW,
                        description={"suggested_value": current_export_limit},
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=100, step=0.1, unit_of_measurement="kW",
                        mode=NumberSelectorMode.BOX,
                    )),
                    # Sigenergy Cloud API credentials for tariff sync
                    vol.Optional(
                        CONF_SIGENERGY_USERNAME,
                        default=current_sigen_username,
                        description={"suggested_value": current_sigen_username},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SIGENERGY_PASSWORD,  # Plain password (recommended)
                        description={"suggested_value": ""},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                    vol.Optional(
                        CONF_SIGENERGY_PASS_ENC,  # Advanced: pre-encoded
                        description={"suggested_value": ""},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                    vol.Optional(
                        CONF_SIGENERGY_DEVICE_ID,
                        default=current_sigen_device_id,
                        description={"suggested_value": current_sigen_device_id},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Required(
                        CONF_SIGENERGY_CLOUD_REGION,
                        default=current_sigen_cloud_region,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in SIGENERGY_CLOUD_REGIONS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_SIGENERGY_STATION_ID,
                        default=current_sigen_station_id,
                        description={"suggested_value": current_sigen_station_id},
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                }
            ),
            errors=errors,
        )

    async def async_step_init_sungrow(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1 for Sungrow users: Configure Modbus connection settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Validate Modbus host
            connection_type = user_input.get(
                CONF_SUNGROW_CONNECTION_TYPE,
                SUNGROW_CONNECTION_DIRECT,
            )
            modbus_host = user_input.get(CONF_SUNGROW_HOST, "").strip()
            default_port = (
                DEFAULT_SUNGROW_IHOMEMANAGER_PORT
                if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER
                else DEFAULT_SUNGROW_PORT
            )
            sungrow_port = user_input.get(CONF_SUNGROW_PORT, default_port)
            sungrow_slave_id = user_input.get(
                CONF_SUNGROW_SLAVE_ID,
                DEFAULT_SUNGROW_SLAVE_ID,
            )
            native_settings = {}
            if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE:
                native_values = {**self.config_entry.data, **self.config_entry.options, **user_input}
                native_error = await validate_sungrow_native_connection(self.hass, native_values)
                if native_error:
                    errors["base"] = native_error
                else:
                    from .sungrow_ihomemanager_config import native_connection_settings
                    native_settings = native_connection_settings(native_values)

            if not modbus_host:
                errors["base"] = "sungrow_host_required"
            elif (
                connection_type == SUNGROW_CONNECTION_IHOMEMANAGER
                and int(sungrow_port) not in (503, 504)
            ):
                errors["base"] = "sungrow_ihomemanager_plaintext_port_required"
            elif self._sungrow_ac_inverter_conflicts(
                modbus_host,
                sungrow_port,
                sungrow_slave_id,
            ):
                errors["base"] = "sungrow_modbus_conflict"
            elif not errors:
                # Store provider and Sungrow settings
                self._provider = user_input.get(CONF_ELECTRICITY_PROVIDER, "amber")

                # Update config entry data with Sungrow Modbus settings
                new_data = dict(self.config_entry.data)
                new_options = dict(self.config_entry.options)
                new_data.update(getattr(self, "_pending_sungrow_profile_updates", {}))
                new_options.update(getattr(self, "_pending_sungrow_profile_updates", {}))
                new_data.update(native_settings)
                new_options.update(native_settings)
                profile_id = {SUNGROW_CONNECTION_DIRECT: "sungrow_direct",
                              SUNGROW_CONNECTION_IHOMEMANAGER: "sungrow_ihomemanager",
                              SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE: "sungrow_ihomemanager_native"}[connection_type]
                new_data[CONF_BATTERY_CONNECTION_PROFILE] = profile_id
                new_options[CONF_BATTERY_CONNECTION_PROFILE] = profile_id
                if (connection_type == SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE
                        and self._get_option(CONF_SUNGROW_CONNECTION_TYPE) != connection_type):
                    new_data[CONF_MONITORING_MODE] = True
                    new_options[CONF_MONITORING_MODE] = True
                new_data[CONF_SUNGROW_CONNECTION_TYPE] = connection_type
                new_data[CONF_SUNGROW_HOST] = modbus_host
                new_data[CONF_SUNGROW_PORT] = sungrow_port
                new_data[CONF_SUNGROW_SLAVE_ID] = sungrow_slave_id
                new_options[CONF_SUNGROW_CONNECTION_TYPE] = connection_type
                new_options[CONF_SUNGROW_HOST] = modbus_host
                new_options[CONF_SUNGROW_PORT] = sungrow_port
                new_options[CONF_SUNGROW_SLAVE_ID] = sungrow_slave_id
                if connection_type == SUNGROW_CONNECTION_IHOMEMANAGER:
                    new_data[CONF_MONITORING_MODE] = True
                    new_options[CONF_MONITORING_MODE] = True
                self._remove_legacy_sungrow_dual_options(new_data, new_options)

                if not errors:
                    monitoring_handoff = (
                        (connection_type in (SUNGROW_CONNECTION_IHOMEMANAGER, SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE)
                         or self._get_option(CONF_SUNGROW_CONNECTION_TYPE) == SUNGROW_CONNECTION_IHOMEMANAGER_NATIVE)
                        and not bool(
                            self._get_option(
                                CONF_MONITORING_MODE,
                                self.config_entry.data.get(
                                    CONF_MONITORING_MODE,
                                    False,
                                ),
                            )
                        )
                    )
                    if monitoring_handoff:
                        try:
                            await async_prepare_monitoring_handoff(
                                self.hass,
                                self.config_entry,
                            )
                        except Exception as err:
                            finish_monitoring_handoff(
                                self.hass,
                                self.config_entry,
                            )
                            _LOGGER.warning(
                                "Sungrow iHomeManager telemetry-only mode was "
                                "not enabled because control cleanup failed: %s",
                                err,
                            )
                            return self.async_abort(
                                reason="monitoring_cleanup_failed"
                            )
                    try:
                        self.hass.config_entries.async_update_entry(
                            self.config_entry,
                            data=new_data,
                            options=new_options,
                        )
                    finally:
                        if monitoring_handoff:
                            finish_monitoring_handoff(
                                self.hass,
                                self.config_entry,
                            )

                    # Route to provider-specific step
                    if self._provider == "amber":
                        return await self.async_step_amber_options()
                    elif self._provider == "flow_power":
                        return await self.async_step_flow_power_options()
                    elif self._provider in CUSTOM_TOU_PROVIDER_OPTIONS:
                        return await self._async_route_custom_tou_options(self._provider)
                    elif self._provider == "octopus":
                        return await self.async_step_octopus_options()
                    elif self._provider == "epex":
                        return await self.async_step_epex_options()
                    elif self._provider == "nz":
                        return await self.async_step_nz_options()

        current_provider = self._get_option(CONF_ELECTRICITY_PROVIDER, "amber")
        current_connection_type = self._get_option(
            CONF_SUNGROW_CONNECTION_TYPE,
            SUNGROW_CONNECTION_DIRECT,
        )
        current_host = self._get_option(CONF_SUNGROW_HOST, "")
        current_port = self._get_option(
            CONF_SUNGROW_PORT,
            (
                DEFAULT_SUNGROW_IHOMEMANAGER_PORT
                if current_connection_type == SUNGROW_CONNECTION_IHOMEMANAGER
                else DEFAULT_SUNGROW_PORT
            ),
        )
        current_slave_id = self._get_option(
            CONF_SUNGROW_SLAVE_ID, DEFAULT_SUNGROW_SLAVE_ID
        )
        return self.async_show_form(
            step_id="init_sungrow",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ELECTRICITY_PROVIDER,
                        default=current_provider,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in ELECTRICITY_PROVIDERS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Required(
                        CONF_SUNGROW_CONNECTION_TYPE,
                        default=current_connection_type,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=key, label=label)
                                for key, label in SUNGROW_CONNECTION_TYPES.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_SUNGROW_HOST,
                        default=current_host,
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Optional(
                        CONF_SUNGROW_PORT,
                        default=current_port,
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_SUNGROW_SLAVE_ID,
                        default=current_slave_id,
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=247, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    **sungrow_native_schema({**self.config_entry.data, **self.config_entry.options}),
                }
            ),
            errors=errors,
        )

    async def async_step_init_foxess(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1 for FoxESS users: configure connection settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Validate connection
            conn_type = user_input.get(
                CONF_FOXESS_CONNECTION_TYPE, FOXESS_CONNECTION_TCP
            )
            modbus_host = user_input.get(CONF_FOXESS_HOST, "").strip()
            serial_port = user_input.get(CONF_FOXESS_SERIAL_PORT, "").strip()
            cloud_api_key = user_input.get(CONF_FOXESS_CLOUD_API_KEY, "").strip()
            cloud_device_sn = user_input.get(CONF_FOXESS_CLOUD_DEVICE_SN, "").strip()
            entity_entry_id = user_input.get(CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID, "").strip()
            entity_prefix = user_input.get(CONF_FOXESS_ENTITY_PREFIX, "").strip()
            entity_entries = _foxess_modbus_entry_options(self.hass)
            if conn_type == FOXESS_CONNECTION_ENTITY and not entity_entry_id and len(entity_entries) == 1:
                entity_entry_id = entity_entries[0]["value"]

            if conn_type == FOXESS_CONNECTION_TCP and not modbus_host:
                errors["base"] = "foxess_host_required"
            elif conn_type == FOXESS_CONNECTION_SERIAL and not serial_port:
                errors["base"] = "foxess_serial_required"
            elif conn_type == FOXESS_CONNECTION_CLOUD and (not cloud_api_key or not cloud_device_sn):
                errors["base"] = "foxess_cloud_required"
            elif conn_type == FOXESS_CONNECTION_ENTITY:
                valid, error = await _validate_foxess_entity_bridge(
                    self.hass,
                    entity_entry_id,
                    entity_prefix,
                )
                if not valid:
                    errors["base"] = error or "foxess_entity_connect_failed"

            if not errors:
                self._provider = user_input.get(CONF_ELECTRICITY_PROVIDER, "amber")

                # Update config entry data with FoxESS settings
                new_data = dict(self.config_entry.data)
                new_data[CONF_FOXESS_CONNECTION_TYPE] = conn_type
                if conn_type == FOXESS_CONNECTION_TCP:
                    new_data[CONF_FOXESS_HOST] = modbus_host
                    new_data[CONF_FOXESS_PORT] = user_input.get(
                        CONF_FOXESS_PORT, DEFAULT_FOXESS_PORT
                    )
                elif conn_type == FOXESS_CONNECTION_SERIAL:
                    new_data[CONF_FOXESS_SERIAL_PORT] = serial_port
                    new_data[CONF_FOXESS_SERIAL_BAUDRATE] = user_input.get(
                        CONF_FOXESS_SERIAL_BAUDRATE, DEFAULT_FOXESS_SERIAL_BAUDRATE
                    )
                elif conn_type == FOXESS_CONNECTION_ENTITY:
                    if entity_entry_id:
                        new_data[CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID] = entity_entry_id
                    else:
                        new_data.pop(CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID, None)
                    if entity_prefix:
                        new_data[CONF_FOXESS_ENTITY_PREFIX] = entity_prefix
                    else:
                        new_data.pop(CONF_FOXESS_ENTITY_PREFIX, None)
                else:
                    new_data[CONF_FOXESS_CLOUD_API_KEY] = cloud_api_key
                    new_data[CONF_FOXESS_CLOUD_DEVICE_SN] = cloud_device_sn
                new_data[CONF_FOXESS_SLAVE_ID] = user_input.get(
                    CONF_FOXESS_SLAVE_ID, DEFAULT_FOXESS_SLAVE_ID
                )

                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )

                # Route to provider-specific step
                if self._provider == "amber":
                    return await self.async_step_amber_options()
                elif self._provider == "flow_power":
                    return await self.async_step_flow_power_options()
                elif self._provider in CUSTOM_TOU_PROVIDER_OPTIONS:
                    return await self._async_route_custom_tou_options(self._provider)
                elif self._provider == "octopus":
                    return await self.async_step_octopus_options()
                elif self._provider == "epex":
                    return await self.async_step_epex_options()
                elif self._provider == "nz":
                    return await self.async_step_nz_options()

        current_provider = self._get_option(CONF_ELECTRICITY_PROVIDER, "amber")
        current_conn_type = self._get_option(
            CONF_FOXESS_CONNECTION_TYPE, FOXESS_CONNECTION_TCP
        )
        current_host = self._get_option(CONF_FOXESS_HOST, "")
        current_port = self._get_option(CONF_FOXESS_PORT, DEFAULT_FOXESS_PORT)
        current_slave_id = self._get_option(
            CONF_FOXESS_SLAVE_ID, DEFAULT_FOXESS_SLAVE_ID
        )
        current_serial_port = self._get_option(CONF_FOXESS_SERIAL_PORT, "")
        current_baudrate = self._get_option(
            CONF_FOXESS_SERIAL_BAUDRATE, DEFAULT_FOXESS_SERIAL_BAUDRATE
        )
        current_cloud_api_key = self._get_option(CONF_FOXESS_CLOUD_API_KEY, "")
        current_cloud_device_sn = self._get_option(CONF_FOXESS_CLOUD_DEVICE_SN, "")
        current_entity_entry_id = self._get_option(CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID, "")
        current_entity_prefix = self._get_option(CONF_FOXESS_ENTITY_PREFIX, "")
        foxess_conn_types_legacy = {
            FOXESS_CONNECTION_TCP: "Modbus TCP",
            FOXESS_CONNECTION_SERIAL: "RS485 Serial",
            FOXESS_CONNECTION_CLOUD: "FoxESS Cloud API",
            FOXESS_CONNECTION_ENTITY: "Entity bridge (foxess_modbus)",
        }

        schema_fields: dict[Any, Any] = {
            vol.Required(
                CONF_ELECTRICITY_PROVIDER,
                default=current_provider,
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in ELECTRICITY_PROVIDERS.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Required(
                CONF_FOXESS_CONNECTION_TYPE,
                default=current_conn_type,
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in foxess_conn_types_legacy.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                CONF_FOXESS_HOST,
                default=current_host,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_FOXESS_PORT,
                default=current_port,
            ): NumberSelector(NumberSelectorConfig(
                min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_FOXESS_SLAVE_ID,
                default=current_slave_id,
            ): NumberSelector(NumberSelectorConfig(
                min=1, max=247, step=1, mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_FOXESS_SERIAL_PORT,
                default=current_serial_port,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_FOXESS_SERIAL_BAUDRATE,
                default=current_baudrate,
            ): NumberSelector(NumberSelectorConfig(
                min=300, max=115200, step=1, mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_FOXESS_CLOUD_API_KEY,
                default=current_cloud_api_key,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Optional(
                CONF_FOXESS_CLOUD_DEVICE_SN,
                default=current_cloud_device_sn,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
        }
        entity_entry_options = _foxess_modbus_entry_options(self.hass)
        if entity_entry_options:
            schema_fields[
                vol.Optional(
                    CONF_FOXESS_ENTITY_CONFIG_ENTRY_ID,
                    default=current_entity_entry_id or entity_entry_options[0]["value"],
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=entity_entry_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        schema_fields[
            vol.Optional(CONF_FOXESS_ENTITY_PREFIX, default=current_entity_prefix)
        ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

        return self.async_show_form(
            step_id="init_foxess",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
        )

    async def async_step_init_goodwe(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1 for GoodWe users: configure connection settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            goodwe_host = user_input.get(CONF_GOODWE_HOST, "").strip()

            if not goodwe_host:
                errors["base"] = "goodwe_connect_failed"
            else:
                ems_prefix = user_input.get(CONF_GOODWE_EMS_ENTITY_PREFIX, "").strip()
                protocol = user_input.get(CONF_GOODWE_PROTOCOL, "udp")
                ems_control_mode = resolve_goodwe_ems_control_mode_for_protocol(
                    self.hass,
                    user_input.get(CONF_GOODWE_EMS_CONTROL_MODE),
                    ems_prefix,
                    protocol,
                )
                resolved_ems_prefix = (
                    resolve_goodwe_ems_entity_prefix(self.hass, ems_prefix)
                    if ems_control_mode == GOODWE_EMS_CONTROL_ENTITY
                    else ems_prefix
                )
                ems_error = validate_goodwe_ems_control_mode(
                    self.hass,
                    ems_control_mode,
                    resolved_ems_prefix,
                )
                if ems_error:
                    errors["base"] = ems_error
                else:
                    self._provider = user_input.get(CONF_ELECTRICITY_PROVIDER, "amber")

                    # Update config entry data with GoodWe settings
                    new_data = dict(self.config_entry.data)
                    new_data[CONF_GOODWE_HOST] = goodwe_host
                    new_data[CONF_GOODWE_PORT] = resolve_goodwe_port(
                        protocol, user_input.get(CONF_GOODWE_PORT)
                    )
                    new_data[CONF_GOODWE_PROTOCOL] = protocol
                    new_data[CONF_GOODWE_EMS_CONTROL_MODE] = ems_control_mode
                    if ems_control_mode == GOODWE_EMS_CONTROL_ENTITY:
                        new_data[CONF_GOODWE_EMS_ENTITY_PREFIX] = resolved_ems_prefix
                    else:
                        new_data.pop(CONF_GOODWE_EMS_ENTITY_PREFIX, None)

                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=new_data
                    )

                    # Route to provider-specific step
                    if self._provider == "amber":
                        return await self.async_step_amber_options()
                    elif self._provider == "flow_power":
                        return await self.async_step_flow_power_options()
                    elif self._provider in CUSTOM_TOU_PROVIDER_OPTIONS:
                        return await self._async_route_custom_tou_options(self._provider)
                    elif self._provider == "octopus":
                        return await self.async_step_octopus_options()
                    elif self._provider == "epex":
                        return await self.async_step_epex_options()
                    elif self._provider == "nz":
                        return await self.async_step_nz_options()

        current_provider = self._get_option(CONF_ELECTRICITY_PROVIDER, "amber")
        current_host = self._get_option(CONF_GOODWE_HOST, "")
        current_protocol = self._get_option(CONF_GOODWE_PROTOCOL, "udp")
        current_port = resolve_goodwe_port(
            current_protocol,
            self._get_option(CONF_GOODWE_PORT, DEFAULT_GOODWE_PORT_UDP),
        )
        current_ems_prefix_init = self._get_option(CONF_GOODWE_EMS_ENTITY_PREFIX, "")
        current_ems_control_mode_init = resolve_goodwe_ems_control_mode(
            self._get_option(CONF_GOODWE_EMS_CONTROL_MODE, None),
            current_ems_prefix_init,
        )
        goodwe_protocols_legacy = {
            "udp": "UDP direct control (port 8899)",
            "tcp": "TCP / LAN Kit-20 (port 502)",
        }

        return self.async_show_form(
            step_id="init_goodwe",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ELECTRICITY_PROVIDER,
                        default=current_provider,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in ELECTRICITY_PROVIDERS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Required(
                        CONF_GOODWE_HOST,
                        default=current_host,
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Required(
                        CONF_GOODWE_PROTOCOL,
                        default=current_protocol,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in goodwe_protocols_legacy.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_GOODWE_PORT,
                        default=current_port,
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_GOODWE_EMS_CONTROL_MODE,
                        default=current_ems_control_mode_init,
                    ): SelectSelector(SelectSelectorConfig(
                        options=goodwe_ems_control_options(),
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_GOODWE_EMS_ENTITY_PREFIX,
                        default=current_ems_prefix_init or "goodwe",
                        description={
                            "suggested_value": current_ems_prefix_init or "goodwe"
                        },
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                }
            ),
            errors=errors,
        )

    async def async_step_agl_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Update AGL Battery Rewards rates before editing import periods."""
        if user_input is not None:
            peak_rate = float(
                user_input.get(
                    CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                    DEFAULT_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                )
            )
            offpeak_rate = float(
                user_input.get(
                    CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                    DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                )
            )
            daily_supply_charge = float(
                user_input.get(
                    CONF_DAILY_SUPPLY_CHARGE,
                    self._get_option(CONF_DAILY_SUPPLY_CHARGE, 0.0),
                )
            )
            monthly_supply_charge = float(
                user_input.get(
                    CONF_MONTHLY_SUPPLY_CHARGE,
                    self._get_option(CONF_MONTHLY_SUPPLY_CHARGE, 0.0),
                )
            )
            self._agl_peak_export_rate = peak_rate
            self._agl_offpeak_export_rate = offpeak_rate
            import_schedule = user_input.get(
                CONF_AGL_IMPORT_SCHEDULE,
                self._get_option(
                    CONF_AGL_IMPORT_SCHEDULE, AGL_IMPORT_SCHEDULE_MANUAL
                ),
            )
            self._amber_options = {
                CONF_ELECTRICITY_PROVIDER: "agl",
                CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE: peak_rate,
                CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE: offpeak_rate,
                CONF_DAILY_SUPPLY_CHARGE: daily_supply_charge,
                CONF_MONTHLY_SUPPLY_CHARGE: monthly_supply_charge,
                CONF_AGL_IMPORT_SCHEDULE: import_schedule,
            }
            if import_schedule == AGL_IMPORT_SCHEDULE_AUSGRID_SEASONAL:
                from .agl import build_ausgrid_seasonal_import_periods

                rate_keys = (
                    CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE,
                    CONF_AGL_SUMMER_PEAK_IMPORT_RATE,
                    CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE,
                    CONF_AGL_WINTER_PEAK_IMPORT_RATE,
                )
                rates = {
                    key: float(user_input.get(key, self._get_option(key, 20.0)))
                    for key in rate_keys
                }
                self._tariff_seasons, periods = build_ausgrid_seasonal_import_periods(
                    summer_offpeak_rate=rates[CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE] / 100,
                    summer_peak_rate=rates[CONF_AGL_SUMMER_PEAK_IMPORT_RATE] / 100,
                    winter_offpeak_rate=rates[CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE] / 100,
                    winter_peak_rate=rates[CONF_AGL_WINTER_PEAK_IMPORT_RATE] / 100,
                )
                self._tariff_plan_name = "AGL / Ausgrid Seasonal TOU"
                self._tariff_offpeak_rate = rates[CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE] / 100
                self._tariff_fit_rate = offpeak_rate / 100
                self._amber_options.update(rates)
                await self._save_custom_tariff(
                    self._build_tariff_from_periods_compat(periods)
                )
                return await self.async_step_demand_charge_options()
            return await self.async_step_custom_tariff_options()

        return self.async_show_form(
            step_id="agl_options",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_AGL_IMPORT_SCHEDULE,
                        default=self._get_option(
                            CONF_AGL_IMPORT_SCHEDULE,
                            AGL_IMPORT_SCHEDULE_MANUAL,
                        ),
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=key, label=label)
                            for key, label in AGL_IMPORT_SCHEDULES.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE,
                        default=self._get_option(
                            CONF_AGL_SUMMER_OFFPEAK_IMPORT_RATE, 20.0
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=200, step=0.01,
                        unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_AGL_SUMMER_PEAK_IMPORT_RATE,
                        default=self._get_option(
                            CONF_AGL_SUMMER_PEAK_IMPORT_RATE, 35.0
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=200, step=0.01,
                        unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE,
                        default=self._get_option(
                            CONF_AGL_WINTER_OFFPEAK_IMPORT_RATE, 20.0
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=200, step=0.01,
                        unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_AGL_WINTER_PEAK_IMPORT_RATE,
                        default=self._get_option(
                            CONF_AGL_WINTER_PEAK_IMPORT_RATE, 35.0
                        ),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=200, step=0.01,
                        unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                        default=self._get_option(
                            CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                            DEFAULT_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=200,
                            step=0.01,
                            unit_of_measurement=self._selector_unit(),
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                        default=self._get_option(
                            CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                            DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=200,
                            step=0.01,
                            unit_of_measurement=self._selector_unit(),
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_DAILY_SUPPLY_CHARGE,
                        default=self._get_option(CONF_DAILY_SUPPLY_CHARGE, 0.0),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.0,
                            max=500.0,
                            step=0.01,
                            unit_of_measurement=self._selector_unit("daily"),
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Optional(
                        CONF_MONTHLY_SUPPLY_CHARGE,
                        default=self._get_option(CONF_MONTHLY_SUPPLY_CHARGE, 0.0),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0.0,
                            max=500.0,
                            step=0.01,
                            unit_of_measurement=self._selector_unit("monthly"),
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
        )

    async def _async_route_custom_tou_options(self, provider: str) -> FlowResult:
        """Route custom/static TOU providers to their relevant options step."""
        if provider == "agl":
            return await self.async_step_agl_options()
        if provider in ("other", "tou_only"):
            # Saving the tariff store alone does not change the config entry.
            # Carry the selected provider through the shared pricing finish
            # step so reload stops polling the former dynamic provider.
            self._amber_options = {CONF_ELECTRICITY_PROVIDER: provider}
            return await self.async_step_custom_tariff_options()
        return await self.async_step_globird_options()

    async def _async_route_to_provider_options(self) -> FlowResult:
        """Continue the options flow into the electricity-provider-specific step.

        `self._provider` is only set when the user entered this router via
        async_step_pricing (which explicitly assigns it). Other entry points —
        notably async_step_powersync_token after a Tesla sign-in — also call
        this router but never touch `_provider`, which used to raise
        AttributeError and surface to the user as "Unknown error" in the
        Tesla sign-in dialog. Fall back to the persisted provider on the
        config entry so every path into this function is valid.
        """
        if (
            self._effective_battery_system() == BATTERY_SYSTEM_TESLA
            and not self.config_entry.data.get(CONF_TESLA_ENERGY_SITE_ID)
        ):
            return await self.async_step_tesla_site()
        provider = getattr(self, "_provider", None) or self._get_option(
            CONF_ELECTRICITY_PROVIDER, "amber"
        )
        self._provider = provider
        if provider == "amber":
            return await self.async_step_amber_options()
        if provider == "flow_power":
            return await self.async_step_flow_power_options()
        if provider in CUSTOM_TOU_PROVIDER_OPTIONS:
            return await self._async_route_custom_tou_options(provider)
        if provider == "localvolts":
            return await self.async_step_localvolts_options()
        if provider == tesla_electric.PROVIDER:
            return await self.async_step_tesla_electric_options()
        if provider == "octopus":
            return await self.async_step_octopus_options()
        if provider == "epex":
            return await self.async_step_epex_options()
        if provider == "nz":
            return await self.async_step_nz_options()
        return await self.async_step_amber_options()

    async def async_step_tesla_site(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Recover the Tesla site removed when another battery backend was selected."""
        from . import get_tesla_api_token

        errors: dict[str, str] = {}
        token, provider = get_tesla_api_token(self.hass, self.config_entry)
        sites = getattr(self, "_connection_tesla_sites", None)
        if getattr(self, "_connection_tesla_identity", None) != (provider, token):
            sites = None
        if sites is None:
            validators = {
                TESLA_PROVIDER_POWERSYNC: validate_powersync_token,
                TESLA_PROVIDER_TESLEMETRY: validate_teslemetry_token,
                TESLA_PROVIDER_FLEET_API: validate_fleet_api_token,
            }
            result = (
                await validators[provider](self.hass, token)
                if token and provider in validators
                else {"success": False, "error": "invalid_auth"}
            )
            sites = {
                str(site["energy_site_id"]): site.get("site_name") or str(site["energy_site_id"])
                for site in result.get("sites", [])
                if site.get("energy_site_id")
            } if result["success"] else {}
            if sites:
                self._connection_tesla_sites = sites
                self._connection_tesla_identity = (provider, token)
                self._connection_tesla_base_url = result.get("base_url")
            else:
                errors["base"] = result.get("error", "no_energy_sites")

        if user_input is not None and sites:
            site_id = str(user_input.get(CONF_TESLA_ENERGY_SITE_ID, ""))
            if site_id in sites:
                updates = {CONF_TESLA_ENERGY_SITE_ID: site_id}
                if base_url := getattr(self, "_connection_tesla_base_url", None):
                    updates[CONF_FLEET_API_BASE_URL] = base_url
                return self._save_connection_and_reload(updates)
            errors[CONF_TESLA_ENERGY_SITE_ID] = "invalid_tesla_site"

        return self.async_show_form(
            step_id="tesla_site",
            data_schema=vol.Schema({
                vol.Required(CONF_TESLA_ENERGY_SITE_ID): SelectSelector(SelectSelectorConfig(
                    options=[SelectOptionDict(value=site_id, label=f"{name} ({site_id})")
                             for site_id, name in sites.items()],
                    mode=SelectSelectorMode.DROPDOWN,
                )),
            } if sites else {}),
            errors=errors,
        )

    async def async_step_powersync_token(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step to enter a PowerSync.cc proxy token (options flow path).

        Shown whenever the user picks PowerSync as the Tesla provider in the
        options flow. If a valid psync_ token is already saved, the user can
        submit empty to keep it. Otherwise they must paste a new one.
        """
        errors: dict[str, str] = {}
        current_token = self.config_entry.data.get(CONF_TESLEMETRY_API_TOKEN, "") or ""
        has_current_powersync_token = current_token.startswith("psync_")

        if user_input is not None:
            token = user_input.get(CONF_TESLEMETRY_API_TOKEN, "").strip()

            if not token and has_current_powersync_token:
                # Empty submission + existing token → keep the current one
                new_data = dict(self.config_entry.data)
                new_data[CONF_TESLA_API_PROVIDER] = TESLA_PROVIDER_POWERSYNC
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )
                return await self._async_route_to_provider_options()

            if not token:
                errors["base"] = "no_token_provided"
            else:
                validation_result = await validate_powersync_token(self.hass, token)
                if validation_result["success"]:
                    new_data = dict(self.config_entry.data)
                    new_data[CONF_TESLA_API_PROVIDER] = TESLA_PROVIDER_POWERSYNC
                    new_data[CONF_TESLEMETRY_API_TOKEN] = token
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=new_data
                    )
                    return await self._async_route_to_provider_options()
                errors["base"] = validation_result.get("error", "unknown")

        if has_current_powersync_token:
            instructions = (
                "A PowerSync token is already saved.\n\n"
                "Leave the field blank and press **Submit** to keep the current token, "
                "or paste a new `psync_` token below to update it.\n\n"
                f"To get a new token, sign in again at:\n\n**{POWERSYNC_AUTH_START_URL}**"
            )
        else:
            instructions = (
                "1. Open this URL in a browser and sign in with your Tesla account:\n\n"
                f"**{POWERSYNC_AUTH_START_URL}**\n\n"
                "2. After signing in, you'll get a token starting with `psync_`.\n\n"
                "3. Paste it below to connect.\n\n"
                "Your Tesla credentials are never seen by PowerSync — Tesla handles "
                "authentication and we only receive a token to call the Fleet API on your behalf."
            )

        return self.async_show_form(
            step_id="powersync_token",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_TESLEMETRY_API_TOKEN,
                        default="",
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                }
            ),
            errors=errors,
            description_placeholders={
                "auth_url": POWERSYNC_AUTH_START_URL,
                "instructions": instructions,
            },
        )

    async def async_step_teslemetry_token(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step to enter a Teslemetry API token (options flow path).

        Shown whenever the user picks Teslemetry as the Tesla provider in the
        options flow. If a valid Teslemetry token is already saved, the user
        can submit empty to keep it. Otherwise they must paste a new one.
        """
        errors: dict[str, str] = {}
        current_token = self.config_entry.data.get(CONF_TESLEMETRY_API_TOKEN, "") or ""
        # A "current Teslemetry token" is one that's set and isn't a psync_ token
        has_current_teslemetry_token = bool(
            current_token
        ) and not current_token.startswith("psync_")

        if user_input is not None:
            token = user_input.get(CONF_TESLEMETRY_API_TOKEN, "").strip()

            if not token and has_current_teslemetry_token:
                # Keep current token, just update provider
                new_data = dict(self.config_entry.data)
                new_data[CONF_TESLA_API_PROVIDER] = TESLA_PROVIDER_TESLEMETRY
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )
                return await self._async_route_to_provider_options()

            if not token:
                errors["base"] = "no_token_provided"
            else:
                validation_result = await validate_teslemetry_token(self.hass, token)
                if validation_result["success"]:
                    new_data = dict(self.config_entry.data)
                    new_data[CONF_TESLA_API_PROVIDER] = TESLA_PROVIDER_TESLEMETRY
                    new_data[CONF_TESLEMETRY_API_TOKEN] = token
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=new_data
                    )
                    return await self._async_route_to_provider_options()
                errors["base"] = validation_result.get("error", "unknown")

        if has_current_teslemetry_token:
            instructions = (
                "A Teslemetry API token is already saved.\n\n"
                "Leave the field blank and press **Submit** to keep the current token, "
                "or paste a new token from teslemetry.com to update it."
            )
        else:
            instructions = (
                "Enter your Teslemetry API token. You can get this from teslemetry.com."
            )

        return self.async_show_form(
            step_id="teslemetry_token",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_TESLEMETRY_API_TOKEN,
                        default="",
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                }
            ),
            errors=errors,
            description_placeholders={
                "instructions": instructions,
            },
        )

    async def async_step_amber_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2a: Amber Electric specific options."""
        battery_system = self.config_entry.data.get(
            CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA
        )
        is_tesla = battery_system == BATTERY_SYSTEM_TESLA
        errors: dict[str, str] = {}

        if user_input is not None:
            user_input = _flatten_form_sections(user_input, AMBER_OPTIONS_SECTIONS)
            new_amber_token = (user_input.get("update_amber_token") or "").strip()
            # Validate a replacement token before saving any provider options.
            if new_amber_token:
                self._pending_amber_token = None
                self._pending_amber_site_id = None
                try:
                    result = await validate_amber_token(self.hass, new_amber_token)
                    if result["success"]:
                        submitted_site_id = user_input.get(CONF_AMBER_SITE_ID)
                        self._opt_amber_sites = result.get("sites", [])
                        valid_submitted_site_id = _validated_amber_site_id(
                            self._opt_amber_sites,
                            submitted_site_id,
                        )
                        self._pending_amber_token = new_amber_token
                        if valid_submitted_site_id:
                            self._pending_amber_site_id = valid_submitted_site_id
                            user_input = dict(user_input)
                            user_input[CONF_AMBER_SITE_ID] = valid_submitted_site_id
                            user_input["update_amber_token"] = ""
                        elif submitted_site_id is not None:
                            errors[CONF_AMBER_SITE_ID] = "invalid_site"
                            user_input = None
                        elif self._opt_amber_sites:
                            user_input = None
                        else:
                            user_input = dict(user_input)
                            user_input["update_amber_token"] = ""
                    else:
                        errors["base"] = "invalid_auth"
                        user_input = None
                except Exception:
                    errors["base"] = "cannot_connect"
                    user_input = None
            elif not (
                self.config_entry.data.get(CONF_AMBER_API_TOKEN)
                or getattr(self, "_pending_amber_token", None)
            ):
                errors["base"] = "no_token_provided"
                user_input = None

        if user_input is not None:
            # Handle site selection before popping other fields
            new_site_id = user_input.pop(CONF_AMBER_SITE_ID, None)
            user_input.pop("update_amber_token", None)

            if new_site_id:
                validated_site_id = _validated_amber_site_id(
                    getattr(self, "_opt_amber_sites", []),
                    new_site_id,
                )
                if validated_site_id is None:
                    errors[CONF_AMBER_SITE_ID] = "invalid_site"
                    user_input = None
                else:
                    self._pending_amber_site_id = validated_site_id
            elif _pending_amber_site_required(
                getattr(self, "_opt_amber_sites", []),
                getattr(self, "_pending_amber_token", None),
                getattr(self, "_pending_amber_site_id", None),
            ):
                errors[CONF_AMBER_SITE_ID] = "invalid_site"
                user_input = None

        if user_input is not None:

            # Store amber options temporarily
            self._amber_options = user_input
            self._amber_options[CONF_ELECTRICITY_PROVIDER] = "amber"

            # Force tariff mode toggle only applies to Tesla - set to False for Sigenergy
            if not is_tesla:
                self._amber_options[CONF_FORCE_TARIFF_MODE_TOGGLE] = False

            # If entered from menu, save this section only and finish
            if getattr(self, "_from_menu", False):
                return self._save_and_finish(self._amber_options)

            # Route to demand charge options page
            return await self.async_step_demand_charge_options()

        # Fetch sites from current stored token (skipped if already cached or just refreshed)
        if not hasattr(self, "_opt_amber_sites"):
            existing_token = self.config_entry.data.get(CONF_AMBER_API_TOKEN, "")
            if existing_token:
                try:
                    result = await validate_amber_token(self.hass, existing_token)
                    self._opt_amber_sites = result.get("sites", []) if result["success"] else []
                except Exception:
                    self._opt_amber_sites = []
            else:
                self._opt_amber_sites = []

        # Build schema dict - conditionally include force mode toggle for Tesla only
        amber_forecast_types = {
            "predicted": "Predicted (Default)",
            "low": "Low (Lower prices expected)",
            "high": "High (Higher prices expected)",
        }

        schema_dict = {
            vol.Optional(
                "update_amber_token",
                default="",
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        }

        # Show site selector whenever we have at least one site (confirms selection for all users)
        opt_sites = getattr(self, "_opt_amber_sites", [])
        if len(opt_sites) >= 1:
            current_site_id = self.config_entry.data.get(CONF_AMBER_SITE_ID, "")
            default_site_id = _preferred_amber_site_id(
                opt_sites,
                current_site_id or None,
            )
            amber_site_list: list[SelectOptionDict] = []
            for site in opt_sites:
                sid = site["id"]
                nmi = site.get("nmi", sid)
                status = site.get("status", "unknown")
                label = f"{nmi} ({'Active' if status == 'active' else status})"
                amber_site_list.append(SelectOptionDict(value=sid, label=label))
            schema_dict[
                vol.Optional(CONF_AMBER_SITE_ID, default=default_site_id)
            ] = SelectSelector(SelectSelectorConfig(
                options=amber_site_list,
                mode=SelectSelectorMode.DROPDOWN,
            ))

        schema_dict.update({
            vol.Optional(
                CONF_AUTO_SYNC_ENABLED,
                default=self._get_option(CONF_AUTO_SYNC_ENABLED, True),
            ): BooleanSelector(),
            vol.Optional(
                CONF_AMBER_FORECAST_TYPE,
                default=self._get_option(CONF_AMBER_FORECAST_TYPE, "predicted"),
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in amber_forecast_types.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                CONF_SPIKE_PROTECTION_ENABLED,
                default=self._get_option(CONF_SPIKE_PROTECTION_ENABLED, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_FORECAST_DISCREPANCY_ALERT,
                default=self._get_option(CONF_FORECAST_DISCREPANCY_ALERT, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_FORECAST_DISCREPANCY_THRESHOLD,
                default=self._get_option(
                    CONF_FORECAST_DISCREPANCY_THRESHOLD,
                    DEFAULT_FORECAST_DISCREPANCY_THRESHOLD,
                ),
            ): NumberSelector(NumberSelectorConfig(
                min=0.0, max=100.0, step=0.1, unit_of_measurement=self._selector_unit(),
                mode=NumberSelectorMode.BOX,
            )),
        })

        # Only show force mode toggle for Tesla (it's a Tesla-specific feature)
        if is_tesla:
            schema_dict[
                vol.Optional(
                    CONF_FORCE_TARIFF_MODE_TOGGLE,
                    default=self._get_option(CONF_FORCE_TARIFF_MODE_TOGGLE, False),
                )
            ] = BooleanSelector()

        schema_dict.update(
            {
                vol.Optional(
                    CONF_EXPORT_BOOST_ENABLED,
                    default=self._get_option(CONF_EXPORT_BOOST_ENABLED, False),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_EXPORT_PRICE_OFFSET,
                    default=self._get_option(CONF_EXPORT_PRICE_OFFSET, 0.0),
                ): NumberSelector(NumberSelectorConfig(
                    min=0.0, max=50.0, step=0.1, unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Optional(
                    CONF_EXPORT_MIN_PRICE,
                    default=self._get_option(CONF_EXPORT_MIN_PRICE, 0.0),
                ): NumberSelector(NumberSelectorConfig(
                    min=0.0, max=100.0, step=0.1, unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )),
                vol.Optional(
                    CONF_EXPORT_BOOST_START,
                    default=self._get_option(
                        CONF_EXPORT_BOOST_START, DEFAULT_EXPORT_BOOST_START
                    ),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(
                    CONF_EXPORT_BOOST_END,
                    default=self._get_option(
                        CONF_EXPORT_BOOST_END, DEFAULT_EXPORT_BOOST_END
                    ),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(
                    CONF_EXPORT_BOOST_THRESHOLD,
                    default=self._get_option(
                        CONF_EXPORT_BOOST_THRESHOLD, DEFAULT_EXPORT_BOOST_THRESHOLD
                    ),
                ): NumberSelector(NumberSelectorConfig(
                    min=0.0, max=50.0, step=0.1, unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )),
                # Chip Mode (inverse of export boost)
                vol.Optional(
                    CONF_CHIP_MODE_ENABLED,
                    default=self._get_option(CONF_CHIP_MODE_ENABLED, False),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_CHIP_MODE_START,
                    default=self._get_option(
                        CONF_CHIP_MODE_START, DEFAULT_CHIP_MODE_START
                    ),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(
                    CONF_CHIP_MODE_END,
                    default=self._get_option(CONF_CHIP_MODE_END, DEFAULT_CHIP_MODE_END),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(
                    CONF_CHIP_MODE_THRESHOLD,
                    default=self._get_option(
                        CONF_CHIP_MODE_THRESHOLD, DEFAULT_CHIP_MODE_THRESHOLD
                    ),
                ): NumberSelector(NumberSelectorConfig(
                    min=0.0, max=200.0, step=0.1, unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )),
            }
        )

        expanded = {
            name for name, toggle in (
                ("export_boost", CONF_EXPORT_BOOST_ENABLED),
                ("chip_mode", CONF_CHIP_MODE_ENABLED),
            )
            if self._get_option(toggle, False)
        }
        return self.async_show_form(
            step_id="amber_options",
            data_schema=vol.Schema(
                _group_form_sections(schema_dict, AMBER_OPTIONS_SECTIONS, expanded)
            ),
            errors=errors,
        )

    async def async_step_demand_charge_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Dedicated step for Network Demand Charge configuration."""
        # If a pricing step chains here but we came from the menu,
        # save the pricing data and finish — don't show demand charge form.
        if (
            user_input is None
            and getattr(self, "_from_menu", False)
            and hasattr(self, "_amber_options")
            and self._amber_options
        ):
            return self._save_and_finish(self._amber_options)

        if user_input is not None:
            # Home Assistant number selectors submit whole-number values as
            # floats, while older releases persisted lower-case day aliases.
            # Store only the canonical forms so a save can also repair legacy
            # entries instead of carrying them into the next reload.
            self._demand_options = dict(user_input)
            self._demand_options[CONF_DEMAND_CHARGE_DAYS] = (
                normalize_demand_charge_days(
                    self._demand_options.get(CONF_DEMAND_CHARGE_DAYS)
                )
            )
            self._demand_options[CONF_DEMAND_CHARGE_BILLING_DAY] = (
                normalize_demand_charge_billing_day(
                    self._demand_options.get(CONF_DEMAND_CHARGE_BILLING_DAY)
                )
            )

            # If entered from menu, save this section only and finish
            if getattr(self, "_from_menu", False):
                return self._save_and_finish(self._demand_options)

            # Route to curtailment options
            return await self.async_step_curtailment_options()

        battery_system = self.config_entry.data.get(
            CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA
        )

        demand_days_options = [
            SelectOptionDict(value="All Days", label="All Days"),
            SelectOptionDict(value="Weekdays Only", label="Weekdays Only"),
            SelectOptionDict(value="Weekends Only", label="Weekends Only"),
        ]
        demand_apply_options = [
            SelectOptionDict(value="Buy Only", label="Buy Only"),
            SelectOptionDict(value="Sell Only", label="Sell Only"),
            SelectOptionDict(value="Both", label="Both"),
        ]

        schema_dict = {
            vol.Optional(
                CONF_DEMAND_CHARGE_ENABLED,
                default=self._get_option(CONF_DEMAND_CHARGE_ENABLED, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_DEMAND_CHARGE_RATE,
                default=self._get_option(CONF_DEMAND_CHARGE_RATE, 10.0),
            ): NumberSelector(NumberSelectorConfig(
                min=0.0, max=100.0, step=0.1, unit_of_measurement=self._selector_unit("demand_rate"),
                mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_DEMAND_CHARGE_START_TIME,
                default=self._get_option(CONF_DEMAND_CHARGE_START_TIME, "14:00"),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_DEMAND_CHARGE_END_TIME,
                default=self._get_option(CONF_DEMAND_CHARGE_END_TIME, "20:00"),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_DEMAND_CHARGE_DAYS,
                default=normalize_demand_charge_days(
                    self._get_option(CONF_DEMAND_CHARGE_DAYS, "All Days")
                ),
            ): SelectSelector(SelectSelectorConfig(
                options=demand_days_options,
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                CONF_DEMAND_CHARGE_BILLING_DAY,
                default=normalize_demand_charge_billing_day(
                    self._get_option(CONF_DEMAND_CHARGE_BILLING_DAY, 1)
                ),
            ): NumberSelector(NumberSelectorConfig(
                min=1, max=31, step=1, mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_DEMAND_CHARGE_APPLY_TO,
                default=self._get_option(CONF_DEMAND_CHARGE_APPLY_TO, "Buy Only"),
            ): SelectSelector(SelectSelectorConfig(
                options=demand_apply_options,
                mode=SelectSelectorMode.DROPDOWN,
            )),
        }

        # Only show artificial price increase for Tesla (Tesla-specific TOU feature)
        if battery_system == BATTERY_SYSTEM_TESLA:
            schema_dict[
                vol.Optional(
                    CONF_DEMAND_ARTIFICIAL_PRICE,
                    default=self._get_option(CONF_DEMAND_ARTIFICIAL_PRICE, False),
                )
            ] = BooleanSelector()

        schema_dict.update(
            {
                vol.Optional(
                    CONF_DEMAND_ALLOW_GRID_CHARGING,
                    default=self._get_option(CONF_DEMAND_ALLOW_GRID_CHARGING, False),
                ): BooleanSelector(),
            }
        )

        return self.async_show_form(
            step_id="demand_charge_options",
            data_schema=vol.Schema(schema_dict),
        )

    async def async_step_curtailment_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Dedicated step for Solar Curtailment configuration."""
        battery_system = self._get_option(
            CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA
        )
        is_sigenergy = battery_system == BATTERY_SYSTEM_SIGENERGY
        is_sungrow = battery_system == BATTERY_SYSTEM_SUNGROW
        is_tesla = battery_system == BATTERY_SYSTEM_TESLA
        is_solplanet = battery_system == BATTERY_SYSTEM_SOLPLANET
        solplanet_entry_id = self._get_option(
            CONF_BATTERY_INTEGRATION_CONFIG_ENTRY_ID, ""
        ) or self._get_option(CONF_SOLPLANET_CONFIG_ENTRY_ID, "")
        solplanet_meters = (
            solplanet_meter_devices(self.hass, solplanet_entry_id)
            if is_solplanet
            else {}
        )

        errors = {}
        if user_input is not None:
            if is_solplanet:
                requested_meter_id = user_input.get(
                    CONF_SOLPLANET_METER_DEVICE_ID,
                    self._get_option(CONF_SOLPLANET_METER_DEVICE_ID),
                )
                resolved_meter = resolve_solplanet_meter(
                    solplanet_meters, requested_meter_id
                )
                meter_curtailment_enabled = user_input.get(
                    CONF_BATTERY_CURTAILMENT_ENABLED, False
                )
                if (
                    requested_meter_id
                    and resolved_meter is None
                    and meter_curtailment_enabled
                ):
                    errors["base"] = "invalid_solplanet_meter"
                elif (
                    meter_curtailment_enabled and resolved_meter is None
                ):
                    errors["base"] = (
                        "solplanet_meter_required"
                        if solplanet_meters
                        else "solplanet_meter_not_found"
                    )
                else:
                    user_input[CONF_SOLPLANET_METER_DEVICE_ID] = (
                        resolved_meter[0] if resolved_meter else ""
                    )
            if user_input.get(SOLAR_STOP_ENABLED, False):
                error = validate_production_entities(
                    self.hass, user_input.get(SOLAR_STOP_ENTITIES, [])
                )
                if error and not errors:
                    errors["base"] = error
                elif not errors and not is_tesla and not user_input.get("solar_production_grid_connected_entity"):
                    errors["base"] = "solar_production_grid_status_required"
                elif not errors and not user_input.get(SOLAR_STOP_ENTITIES) and not user_input.get(CONF_AC_INVERTER_CURTAILMENT_ENABLED, False) and not is_sigenergy:
                    errors["base"] = "solar_production_control_required"
            if errors:
                user_input = None

        if user_input is not None:
            production = self.hass.data.get(DOMAIN, {}).get(
                self.config_entry.entry_id, {}
            ).get("solar_production_runtime")
            production_keys = (
                SOLAR_STOP_ENABLED, SOLAR_STOP_ENTITIES, SOLAR_STOP_ALL_PV,
                "solar_production_power_entity", "solar_production_import_price_entity",
                "solar_production_grid_connected_entity",
                CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
                CONF_AC_INVERTER_CURTAILMENT_ENABLED,
            )
            if production and any(
                user_input.get(key) != self._get_option(key)
                for key in production_keys
            ):
                if not await production.shutdown():
                    return self.async_abort(reason="solar_production_restore_pending")

            # Check if solar curtailment is being disabled
            was_curtailment_enabled = self._get_option(
                CONF_BATTERY_CURTAILMENT_ENABLED, False
            )
            new_curtailment_enabled = user_input.get(
                CONF_BATTERY_CURTAILMENT_ENABLED, False
            )
            previous_solplanet_meter_id = self._get_option(
                CONF_SOLPLANET_METER_DEVICE_ID, ""
            )
            new_solplanet_meter_id = user_input.get(
                CONF_SOLPLANET_METER_DEVICE_ID, ""
            )
            if is_solplanet and (
                (was_curtailment_enabled and not new_curtailment_enabled)
                or previous_solplanet_meter_id != new_solplanet_meter_id
            ):
                entry_data = self.hass.data.get(DOMAIN, {}).get(
                    self.config_entry.entry_id, {}
                )
                restore = entry_data.get("restore_solplanet_curtailment")
                # Not a permanent stop: the form may still be cancelled. Unload
                # restores and stops this runtime when the change is saved.
                if callable(restore) and not await restore():
                    return self.async_abort(
                        reason="solplanet_curtailment_restore_pending"
                    )
                if not callable(restore) and entry_data.get("solplanet_curtailment_restore_state"):
                    return self.async_abort(
                        reason="solplanet_curtailment_restore_pending"
                    )
            was_monitoring_curtailment_enabled = self._get_option(
                CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
                DEFAULT_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
            )
            new_monitoring_curtailment_enabled = bool(
                user_input.get(
                    CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
                    DEFAULT_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
                )
            )

            if was_curtailment_enabled and not new_curtailment_enabled:
                await self._restore_export_rule()
            if (
                was_monitoring_curtailment_enabled
                and not new_monitoring_curtailment_enabled
            ):
                if is_solplanet:
                    restore = self.hass.data.get(DOMAIN, {}).get(
                        self.config_entry.entry_id, {}
                    ).get("restore_solplanet_curtailment")
                    if callable(restore) and not await restore():
                        return self.async_abort(
                            reason="solplanet_curtailment_restore_pending"
                        )
                # Relinquish only curtailment state PowerSync owns before the
                # permission is persisted off. Monitoring Mode remains active
                # and continues to block every unrelated control path.
                await self._restore_owned_curtailment_limits()

            # Store curtailment settings (no weather options here)
            self._curtailment_options = {
                SOLAR_STOP_ENABLED: bool(user_input.get(SOLAR_STOP_ENABLED, False)),
                SOLAR_STOP_ENTITIES: list(user_input.get(SOLAR_STOP_ENTITIES, [])),
                SOLAR_STOP_ALL_PV: bool(user_input.get(SOLAR_STOP_ALL_PV, False)),
                "solar_production_power_entity": user_input.get("solar_production_power_entity", ""),
                "solar_production_import_price_entity": user_input.get("solar_production_import_price_entity", ""),
                "solar_production_grid_connected_entity": user_input.get("solar_production_grid_connected_entity", ""),
                CONF_BATTERY_CURTAILMENT_ENABLED: new_curtailment_enabled,
                CONF_CURTAILMENT_EXPORT_THRESHOLD_CENTS: (
                    normalize_curtailment_export_threshold_cents(
                        user_input.get(
                            CONF_CURTAILMENT_EXPORT_THRESHOLD_CENTS,
                            DEFAULT_CURTAILMENT_EXPORT_THRESHOLD_CENTS,
                        )
                    )
                ),
                CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE: (
                    new_monitoring_curtailment_enabled
                ),
            }
            if is_solplanet:
                self._curtailment_options[CONF_SOLPLANET_METER_DEVICE_ID] = (
                    user_input.get(CONF_SOLPLANET_METER_DEVICE_ID, "")
                )

            # If entered from menu, save curtailment settings and finish
            if getattr(self, "_from_menu", False):
                if is_sigenergy:
                    dc_enabled = user_input.get(
                        CONF_SIGENERGY_DC_CURTAILMENT_ENABLED, False
                    )
                    new_data = dict(self.config_entry.data)
                    new_data[CONF_SIGENERGY_DC_CURTAILMENT_ENABLED] = dc_enabled
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=new_data
                    )
                ac_enabled = user_input.get(
                    CONF_AC_INVERTER_CURTAILMENT_ENABLED, False
                )
                self._curtailment_options[CONF_AC_INVERTER_CURTAILMENT_ENABLED] = (
                    ac_enabled
                )
                if is_tesla:
                    self._curtailment_options[CONF_POWERWALL_OFFGRID_AS_CURTAILMENT] = (
                        user_input.get(CONF_POWERWALL_OFFGRID_AS_CURTAILMENT, False)
                    )
                else:
                    self._curtailment_options[CONF_POWERWALL_OFFGRID_AS_CURTAILMENT] = False
                if ac_enabled:
                    return await self.async_step_inverter_brand()
                return self._save_and_finish(self._curtailment_options)

            if is_sigenergy:
                # Sigenergy DC curtailment - save DC settings to config entry data
                dc_enabled = user_input.get(
                    CONF_SIGENERGY_DC_CURTAILMENT_ENABLED, False
                )
                new_data = dict(self.config_entry.data)
                new_data[CONF_SIGENERGY_DC_CURTAILMENT_ENABLED] = dc_enabled
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )
                # Check if AC inverter curtailment needs configuration
                ac_enabled = user_input.get(
                    CONF_AC_INVERTER_CURTAILMENT_ENABLED, False
                )
                self._curtailment_options[CONF_AC_INVERTER_CURTAILMENT_ENABLED] = (
                    ac_enabled
                )
                if ac_enabled:
                    return await self.async_step_inverter_brand()
                return await self.async_step_weather_options()
            elif is_sungrow:
                # Sungrow battery systems can still have a separate SG-series
                # solar-only inverter that needs its own AC inverter polling path.
                ac_enabled = user_input.get(
                    CONF_AC_INVERTER_CURTAILMENT_ENABLED, False
                )
                self._curtailment_options[CONF_AC_INVERTER_CURTAILMENT_ENABLED] = (
                    ac_enabled
                )
                if ac_enabled:
                    return await self.async_step_inverter_brand()
                return await self.async_step_weather_options()
            elif is_tesla:
                # Tesla - check if AC inverter curtailment needs configuration
                ac_enabled = user_input.get(
                    CONF_AC_INVERTER_CURTAILMENT_ENABLED, False
                )
                self._curtailment_options[CONF_AC_INVERTER_CURTAILMENT_ENABLED] = (
                    ac_enabled
                )
                self._curtailment_options[CONF_POWERWALL_OFFGRID_AS_CURTAILMENT] = (
                    user_input.get(CONF_POWERWALL_OFFGRID_AS_CURTAILMENT, False)
                )

                if ac_enabled:
                    # Route to AC inverter brand selection
                    return await self.async_step_inverter_brand()

                # No AC inverter - route to weather options
                return await self.async_step_weather_options()
            else:
                ac_enabled = user_input.get(
                    CONF_AC_INVERTER_CURTAILMENT_ENABLED, False
                )
                self._curtailment_options[CONF_AC_INVERTER_CURTAILMENT_ENABLED] = (
                    ac_enabled
                )
                self._curtailment_options[CONF_POWERWALL_OFFGRID_AS_CURTAILMENT] = False
                if ac_enabled:
                    return await self.async_step_inverter_brand()
                return await self.async_step_weather_options()

        # Build schema based on battery system
        schema_dict: dict[vol.Marker, Any] = {
            vol.Optional(
                CONF_BATTERY_CURTAILMENT_ENABLED,
                default=self._get_option(CONF_BATTERY_CURTAILMENT_ENABLED, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_AC_INVERTER_CURTAILMENT_ENABLED,
                default=self._get_option(
                    CONF_AC_INVERTER_CURTAILMENT_ENABLED, False
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_CURTAILMENT_EXPORT_THRESHOLD_CENTS,
                default=self._get_option(
                    CONF_CURTAILMENT_EXPORT_THRESHOLD_CENTS,
                    DEFAULT_CURTAILMENT_EXPORT_THRESHOLD_CENTS,
                ),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=-100.0,
                    max=200.0,
                    step=0.1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="c/kWh",
                )
            ),
            vol.Optional(
                CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
                default=self._get_option(
                    CONF_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
                    DEFAULT_CURTAILMENT_CONTROL_IN_MONITORING_MODE,
                ),
            ): BooleanSelector(),
        }
        if is_solplanet:
            configured_meter_id = self._get_option(
                CONF_SOLPLANET_METER_DEVICE_ID, ""
            )
            automatic_meter = resolve_solplanet_meter(
                solplanet_meters, configured_meter_id or None
            )
            if automatic_meter is None:
                automatic_meter = resolve_solplanet_meter(solplanet_meters, None)
            meter_options = [
                SelectOptionDict(label=details["name"], value=device_id)
                for device_id, details in solplanet_meters.items()
            ]
            schema_dict[
                vol.Optional(
                    CONF_SOLPLANET_METER_DEVICE_ID,
                    default=(
                        automatic_meter[0]
                        if automatic_meter
                        else (
                            configured_meter_id
                            if configured_meter_id in solplanet_meters
                            else None
                        )
                    ),
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=meter_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

        schema_dict.update({
            vol.Optional(SOLAR_STOP_ENABLED, default=self._get_option(SOLAR_STOP_ENABLED, False)): BooleanSelector(),
            vol.Optional(SOLAR_STOP_ENTITIES, default=self._get_option(SOLAR_STOP_ENTITIES, [])): EntitySelector(EntitySelectorConfig(domain=["switch", "number"], multiple=True)),
            vol.Optional(SOLAR_STOP_ALL_PV, default=self._get_option(SOLAR_STOP_ALL_PV, False)): BooleanSelector(),
        })
        for key in ("solar_production_power_entity", "solar_production_import_price_entity"):
            current = self._get_option(key)
            schema_dict[vol.Optional(key, description={"suggested_value": current} if current else None)] = EntitySelector(EntitySelectorConfig(domain="sensor"))

        grid_key = "solar_production_grid_connected_entity"
        grid_entity = self._get_option(grid_key)
        schema_dict[vol.Optional(grid_key, description={"suggested_value": grid_entity} if grid_entity else None)] = EntitySelector(EntitySelectorConfig(domain=["binary_sensor", "sensor"]))

        if is_sigenergy:
            # Sigenergy DC curtailment option
            schema_dict[
                vol.Optional(
                    CONF_SIGENERGY_DC_CURTAILMENT_ENABLED,
                    default=self.config_entry.data.get(
                        CONF_SIGENERGY_DC_CURTAILMENT_ENABLED, False
                    ),
                )
            ] = BooleanSelector()
        if is_tesla:
            # Tesla Powerwall off-grid fallback option
            schema_dict[
                vol.Optional(
                    CONF_POWERWALL_OFFGRID_AS_CURTAILMENT,
                    default=self._get_option(
                        CONF_POWERWALL_OFFGRID_AS_CURTAILMENT, False
                    ),
                )
            ] = BooleanSelector()

        return self.async_show_form(
            step_id="curtailment_options",
            errors=errors,
            data_schema=vol.Schema(schema_dict),
        )

    async def async_step_weather_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Weather and solar forecast configuration in options flow."""
        errors: dict[str, str] = {}
        solcast_api_url = ""
        if user_input is not None:
            try:
                solcast_api_url = normalize_solcast_api_url(
                    user_input.get(CONF_SOLCAST_API_URL)
                )
            except SolcastUrlError:
                errors[CONF_SOLCAST_API_URL] = "invalid_solcast_api_url"
        if user_input is not None and not errors:
            solar_forecast_provider = user_input.get(
                CONF_SOLAR_FORECAST_PROVIDER,
                DEFAULT_SOLAR_FORECAST_PROVIDER,
            )
            if solar_forecast_provider not in SOLAR_FORECAST_PROVIDERS:
                solar_forecast_provider = DEFAULT_SOLAR_FORECAST_PROVIDER

            # Store weather and Solcast settings
            weather_options = {
                CONF_NO_SOLAR_INSTALLED: user_input.get(CONF_NO_SOLAR_INSTALLED, False),
                CONF_SOLAR_NOWCAST_ENABLED: user_input.get(
                    CONF_SOLAR_NOWCAST_ENABLED,
                    self._get_option(CONF_SOLAR_NOWCAST_ENABLED, DEFAULT_SOLAR_NOWCAST_ENABLED),
                ) is True,
                CONF_WEATHER_LOCATION: user_input.get(CONF_WEATHER_LOCATION, ""),
                CONF_OPENWEATHERMAP_API_KEY: user_input.get(
                    CONF_OPENWEATHERMAP_API_KEY, ""
                ),
                CONF_WEATHER_ENTITY: _normalize_optional_entity(
                    user_input.get(CONF_WEATHER_ENTITY)
                ),
                CONF_WEATHER_DISPLAY_LOCATION: (
                    user_input.get(CONF_WEATHER_DISPLAY_LOCATION) or ""
                ).strip(),
                CONF_SOLAR_FORECAST_PROVIDER: solar_forecast_provider,
                CONF_SOLCAST_ENABLED: user_input.get(CONF_SOLCAST_ENABLED, False),
                CONF_SOLCAST_API_KEY: (
                    user_input.get(CONF_SOLCAST_API_KEY) or ""
                ).strip(),
                CONF_SOLCAST_RESOURCE_ID: (
                    user_input.get(CONF_SOLCAST_RESOURCE_ID) or ""
                ).strip(),
                CONF_SOLCAST_ESTIMATE_TYPE: user_input.get(
                    CONF_SOLCAST_ESTIMATE_TYPE, DEFAULT_SOLCAST_ESTIMATE_TYPE
                ),
                CONF_SOLCAST_API_URL: solcast_api_url,
                CONF_SOLCAST_VERIFY_SSL: user_input.get(
                    CONF_SOLCAST_VERIFY_SSL, DEFAULT_SOLCAST_VERIFY_SSL
                ) is not False,
            }
            self._remove_legacy_data_keys(
                (
                    CONF_NO_SOLAR_INSTALLED,
                    CONF_SOLAR_NOWCAST_ENABLED,
                    CONF_SOLCAST_ENABLED,
                    CONF_SOLCAST_API_KEY,
                    CONF_SOLCAST_RESOURCE_ID,
                    CONF_SOLCAST_ESTIMATE_TYPE,
                    CONF_SOLCAST_API_URL,
                    CONF_SOLCAST_VERIFY_SSL,
                    CONF_SOLAR_FORECAST_PROVIDER,
                )
            )

            # If entered from menu, save weather settings only and finish
            if getattr(self, "_from_menu", False):
                return self._save_and_finish(weather_options)

            # Combine with previous options - check if came from inverter_config or curtailment_options
            if hasattr(self, "_inverter_options") and self._inverter_options:
                # Came from inverter_config - _inverter_options already has everything except weather
                final_data = {
                    **self._inverter_options,
                    **getattr(self, "_demand_options", {}),
                    **weather_options,
                }
            else:
                # Came directly from curtailment_options
                final_data = {
                    **getattr(self, "_amber_options", {}),
                    **getattr(self, "_demand_options", {}),
                    **getattr(self, "_curtailment_options", {}),
                    **weather_options,
                }

            self._final_options = final_data
            return await self.async_step_ev_charging()

        schema_dict: dict[vol.Marker, Any] = {
            vol.Optional(
                CONF_NO_SOLAR_INSTALLED,
                default=self._get_option(CONF_NO_SOLAR_INSTALLED, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_SOLAR_NOWCAST_ENABLED,
                default=self._get_option(
                    CONF_SOLAR_NOWCAST_ENABLED, DEFAULT_SOLAR_NOWCAST_ENABLED,
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_WEATHER_LOCATION,
                default=self._get_option(CONF_WEATHER_LOCATION, ""),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_OPENWEATHERMAP_API_KEY,
                default=self._get_option(CONF_OPENWEATHERMAP_API_KEY, ""),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        }
        self._add_weather_entity_selector(schema_dict)
        schema_dict.update(
            {
                vol.Optional(
                    CONF_WEATHER_DISPLAY_LOCATION,
                    description={
                        "suggested_value": self._get_option(CONF_WEATHER_DISPLAY_LOCATION, "")
                    },
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(
                    CONF_SOLAR_FORECAST_PROVIDER,
                    default=self._get_option(
                        CONF_SOLAR_FORECAST_PROVIDER,
                        DEFAULT_SOLAR_FORECAST_PROVIDER,
                    ),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=value, label=label)
                            for value, label in SOLAR_FORECAST_PROVIDERS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_SOLCAST_ENABLED,
                    default=self._get_option(CONF_SOLCAST_ENABLED, False),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_SOLCAST_API_KEY,
                    default=self._get_option(CONF_SOLCAST_API_KEY, ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(
                    CONF_SOLCAST_RESOURCE_ID,
                    default=self._get_option(CONF_SOLCAST_RESOURCE_ID, ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(
                    CONF_SOLCAST_ESTIMATE_TYPE,
                    default=self._get_option(
                        CONF_SOLCAST_ESTIMATE_TYPE, DEFAULT_SOLCAST_ESTIMATE_TYPE
                    ),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=value, label=label)
                            for value, label in SOLCAST_ESTIMATE_TYPES.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_SOLCAST_API_URL,
                    description={
                        "suggested_value": (
                            user_input.get(CONF_SOLCAST_API_URL)
                            if user_input is not None
                            else self._get_option(CONF_SOLCAST_API_URL, "")
                        )
                    },
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                vol.Optional(
                    CONF_SOLCAST_VERIFY_SSL,
                    default=self._get_option(
                        CONF_SOLCAST_VERIFY_SSL, DEFAULT_SOLCAST_VERIFY_SSL
                    ),
                ): BooleanSelector(),
            }
        )

        return self.async_show_form(
            step_id="weather_options",
            errors=errors,
            data_schema=vol.Schema(schema_dict),
        )

    async def async_step_inverter_brand(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step for selecting inverter brand for AC-coupled curtailment."""
        if user_input is not None:
            # Store selected brand and proceed to brand-specific config
            self._inverter_brand = user_input.get(CONF_INVERTER_BRAND, "sungrow")
            return await self.async_step_inverter_config()

        # Get current brand from existing config
        current_brand = self._get_option(CONF_INVERTER_BRAND, "sungrow")

        return self.async_show_form(
            step_id="inverter_brand",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_INVERTER_BRAND,
                        default=current_brand,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in INVERTER_BRANDS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                }
            ),
        )

    async def async_step_inverter_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step for configuring inverter-specific settings."""
        errors = {}

        if user_input is not None:
            # Get brand and configuration values
            inverter_brand = getattr(self, "_inverter_brand", None) or self._get_option(
                CONF_INVERTER_BRAND, "sungrow"
            )
            inverter_host = user_input.get(CONF_INVERTER_HOST, "")
            inverter_entity_prefix = (
                user_input.get(CONF_INVERTER_ENTITY_PREFIX, "") or ""
            ).strip()
            inverter_port = user_input.get(CONF_INVERTER_PORT, DEFAULT_INVERTER_PORT)
            inverter_slave_id = user_input.get(
                CONF_INVERTER_SLAVE_ID, DEFAULT_INVERTER_SLAVE_ID
            )
            inverter_model = user_input.get(CONF_INVERTER_MODEL)
            inverter_rated_power_w = user_input.get(CONF_INVERTER_RATED_POWER_W)

            ac_power_entities = []
            follower_unit_ids = ""
            if inverter_brand == "solaredge":
                from .inverters.solaredge import (
                    format_follower_unit_ids,
                    parse_follower_unit_ids,
                )
                from .inverters.solaredge_ac_telemetry import normalize_ac_power_entities

                try:
                    ac_power_entities = normalize_ac_power_entities(
                        user_input.get(CONF_SOLAREDGE_AC_POWER_ENTITIES, [])
                    )
                except ValueError:
                    errors[CONF_SOLAREDGE_AC_POWER_ENTITIES] = "invalid_ac_power_members"
                raw_follower_unit_ids = str(
                    user_input.get(CONF_INVERTER_FOLLOWER_UNIT_IDS) or ""
                ).strip()
                if raw_follower_unit_ids:
                    try:
                        follower_unit_ids = format_follower_unit_ids(
                            parse_follower_unit_ids(
                                raw_follower_unit_ids,
                                primary_unit_id=int(inverter_slave_id),
                            )
                        )
                    except (TypeError, ValueError):
                        errors[CONF_INVERTER_FOLLOWER_UNIT_IDS] = (
                            "solaredge_follower_unit_ids_invalid"
                        )

            # Validate: if battery is Sungrow and AC inverter is also Sungrow,
            # check for IP/port/slave_id conflicts
            battery_system = self.config_entry.data.get(
                CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA
            )
            if battery_system == BATTERY_SYSTEM_SUNGROW and inverter_brand == "sungrow":
                sungrow_host = self.config_entry.data.get(CONF_SUNGROW_HOST, "")
                sungrow_port = self.config_entry.data.get(
                    CONF_SUNGROW_PORT, DEFAULT_SUNGROW_PORT
                )
                sungrow_slave_id = self.config_entry.data.get(
                    CONF_SUNGROW_SLAVE_ID, DEFAULT_SUNGROW_SLAVE_ID
                )

                # AC inverter curtailment uses its own polling/controller path.
                # Pointing it at the same Sungrow hybrid endpoint as the battery
                # coordinator creates a second Modbus client against the SH.
                if (
                    inverter_host == sungrow_host
                    and inverter_port == sungrow_port
                    and inverter_slave_id == sungrow_slave_id
                ):
                    errors["base"] = "sungrow_modbus_conflict"

            if inverter_brand in ("goodwe_entity", "enphase_envoy"):
                prefix_error = ("envoy_entity_prefix_required" if inverter_brand == "enphase_envoy"
                                else "goodwe_entity_prefix_required")
                unavailable_error = ("envoy_entity_unavailable" if inverter_brand == "enphase_envoy"
                                     else "goodwe_entity_unavailable")
                if not inverter_entity_prefix:
                    errors["base"] = prefix_error
                else:
                    from .inverters import get_inverter_controller

                    controller = get_inverter_controller(
                        brand=inverter_brand,
                        host="",
                        model=inverter_model,
                        entity_prefix=inverter_entity_prefix,
                        hass=self.hass,
                    )
                    if controller is None:
                        errors["base"] = unavailable_error
                    else:
                        try:
                            connected = await controller.connect()
                            if not connected:
                                errors["base"] = unavailable_error
                        except Exception as err:
                            _LOGGER.warning(
                                "%s HA entity validation failed: %s", inverter_brand, err
                            )
                            errors["base"] = unavailable_error
                        finally:
                            await controller.disconnect()

            if not errors:
                # Combine amber options, curtailment options, and inverter config
                final_data = {**getattr(self, "_amber_options", {})}
                final_data.update(getattr(self, "_curtailment_options", {}))
                if getattr(self, "_from_menu", False):
                    # Opening the AC inverter menu means the user is enabling
                    # the separate inverter polling/curtailment path.
                    final_data[CONF_AC_INVERTER_CURTAILMENT_ENABLED] = True
                final_data[CONF_INVERTER_BRAND] = inverter_brand
                final_data[CONF_INVERTER_MODEL] = inverter_model
                if inverter_brand == "solaredge":
                    final_data[CONF_SOLAREDGE_AC_POWER_ENTITIES] = ac_power_entities
                    final_data[CONF_INVERTER_FOLLOWER_UNIT_IDS] = follower_unit_ids
                if inverter_brand in ("goodwe_entity", "enphase_envoy"):
                    final_data[CONF_INVERTER_ENTITY_PREFIX] = inverter_entity_prefix
                    final_data[CONF_INVERTER_HOST] = ""
                    final_data[CONF_INVERTER_PORT] = 0
                else:
                    final_data[CONF_INVERTER_HOST] = inverter_host
                    final_data[CONF_INVERTER_PORT] = inverter_port
                if inverter_rated_power_w is not None:
                    final_data[CONF_INVERTER_RATED_POWER_W] = float(
                        inverter_rated_power_w
                    )

                # Only include slave ID for Modbus brands (not Enphase/Zeversolar which use HTTP)
                if inverter_brand not in ("enphase", "zeversolar", "goodwe_entity", "enphase_envoy"):
                    final_data[CONF_INVERTER_SLAVE_ID] = inverter_slave_id
                else:
                    final_data[CONF_INVERTER_SLAVE_ID] = (
                        1  # Default for HTTP-based inverters
                    )

                # Include JWT token, Enlighten credentials, and grid profiles for Enphase (firmware 7.x+)
                if inverter_brand == "enphase":
                    final_data[CONF_INVERTER_TOKEN] = user_input.get(
                        CONF_INVERTER_TOKEN, ""
                    )
                    final_data[CONF_ENPHASE_USERNAME] = user_input.get(
                        CONF_ENPHASE_USERNAME, ""
                    )
                    final_data[CONF_ENPHASE_PASSWORD] = user_input.get(
                        CONF_ENPHASE_PASSWORD, ""
                    )
                    final_data[CONF_ENPHASE_SERIAL] = user_input.get(
                        CONF_ENPHASE_SERIAL, ""
                    )
                    # Grid profile names for profile switching fallback
                    final_data[CONF_ENPHASE_NORMAL_PROFILE] = user_input.get(
                        CONF_ENPHASE_NORMAL_PROFILE, ""
                    )
                    final_data[CONF_ENPHASE_ZERO_EXPORT_PROFILE] = user_input.get(
                        CONF_ENPHASE_ZERO_EXPORT_PROFILE, ""
                    )
                    # Installer mode for grid profile access
                    final_data[CONF_ENPHASE_IS_INSTALLER] = user_input.get(
                        CONF_ENPHASE_IS_INSTALLER, False
                    )

                # Fronius-specific: load following mode (for users without 0W export profile)
                if inverter_brand == "fronius":
                    final_data[CONF_FRONIUS_LOAD_FOLLOWING] = user_input.get(
                        CONF_FRONIUS_LOAD_FOLLOWING, False
                    )

                # Restore SOC threshold for AC inverter curtailment
                final_data[CONF_INVERTER_RESTORE_SOC] = user_input.get(
                    CONF_INVERTER_RESTORE_SOC, DEFAULT_INVERTER_RESTORE_SOC
                )

                # Store inverter config
                self._inverter_options = final_data

                # If entered from menu, save inverter settings only and finish
                if getattr(self, "_from_menu", False):
                    return self._save_and_finish(final_data)

                return await self.async_step_weather_options()

        # Get brand-specific models and defaults
        # Fall back to existing config if _inverter_brand not set (options flow)
        brand = getattr(self, "_inverter_brand", None) or self._get_option(
            CONF_INVERTER_BRAND, "sungrow"
        )
        # Pass battery system to filter out conflicting models (e.g., SH-series when battery is Sungrow)
        battery_system = self.config_entry.data.get(
            CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA
        )
        models = get_models_for_brand(brand, battery_system)
        defaults = get_brand_defaults(brand)

        # Get current values from existing config (for editing)
        current_model = self._get_option(CONF_INVERTER_MODEL)
        # If current model doesn't belong to selected brand, use first model from brand
        if current_model not in models:
            current_model = next(iter(models.keys())) if models else ""

        current_host = self._get_option(CONF_INVERTER_HOST, "")
        current_entity_prefix = self._get_option(CONF_INVERTER_ENTITY_PREFIX, "")
        current_port = self._get_option(CONF_INVERTER_PORT, defaults["port"])
        current_slave_id = self._get_option(
            CONF_INVERTER_SLAVE_ID, defaults["slave_id"]
        )

        # Build brand-specific schema
        schema_dict: dict[vol.Marker, Any] = {
            vol.Required(
                CONF_INVERTER_MODEL,
                default=current_model,
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in models.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
        }

        if brand in ("goodwe_entity", "enphase_envoy"):
            schema_dict[
                vol.Required(
                    CONF_INVERTER_ENTITY_PREFIX,
                    default=current_entity_prefix,
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        else:
            schema_dict[
                vol.Required(CONF_INVERTER_HOST, default=current_host)
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
            schema_dict[
                vol.Required(CONF_INVERTER_PORT, default=current_port)
            ] = NumberSelector(NumberSelectorConfig(
                min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
            ))

        # Only show Slave ID for Modbus brands (not Enphase/Zeversolar which use HTTP)
        if brand not in ("enphase", "zeversolar", "goodwe_entity", "enphase_envoy"):
            schema_dict[
                vol.Required(
                    CONF_INVERTER_SLAVE_ID,
                    default=current_slave_id,
                )
            ] = NumberSelector(NumberSelectorConfig(
                min=1, max=247, step=1, mode=NumberSelectorMode.BOX,
            ))

        # Show JWT token and Enlighten credentials for Enphase (firmware 7.x+)
        if brand == "enphase":
            current_token = self._get_option(CONF_INVERTER_TOKEN, "")
            schema_dict[
                vol.Optional(
                    CONF_INVERTER_TOKEN,
                    default=current_token,
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

            # Enlighten credentials for automatic JWT token refresh (recommended)
            current_enphase_username = self._get_option(CONF_ENPHASE_USERNAME, "")
            schema_dict[
                vol.Optional(
                    CONF_ENPHASE_USERNAME,
                    default=current_enphase_username,
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

            current_enphase_password = self._get_option(CONF_ENPHASE_PASSWORD, "")
            schema_dict[
                vol.Optional(
                    CONF_ENPHASE_PASSWORD,
                    default=current_enphase_password,
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

            current_enphase_serial = self._get_option(CONF_ENPHASE_SERIAL, "")
            schema_dict[
                vol.Optional(
                    CONF_ENPHASE_SERIAL,
                    default=current_enphase_serial,
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

            # Grid profile names for profile switching fallback (when DPEL/DER unavailable)
            current_normal_profile = self._get_option(CONF_ENPHASE_NORMAL_PROFILE, "")
            schema_dict[
                vol.Optional(
                    CONF_ENPHASE_NORMAL_PROFILE,
                    default=current_normal_profile,
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

            current_zero_export_profile = self._get_option(
                CONF_ENPHASE_ZERO_EXPORT_PROFILE, ""
            )
            schema_dict[
                vol.Optional(
                    CONF_ENPHASE_ZERO_EXPORT_PROFILE,
                    default=current_zero_export_profile,
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

            # Installer mode for grid profile access
            current_is_installer = self._get_option(CONF_ENPHASE_IS_INSTALLER, False)
            schema_dict[
                vol.Optional(
                    CONF_ENPHASE_IS_INSTALLER,
                    default=current_is_installer,
                )
            ] = BooleanSelector()

        # Fronius-specific: load following mode (for users without 0W export profile)
        if brand == "fronius":
            current_load_following = self._get_option(
                CONF_FRONIUS_LOAD_FOLLOWING, False
            )
            schema_dict[
                vol.Optional(
                    CONF_FRONIUS_LOAD_FOLLOWING,
                    default=current_load_following,
                    description={"suggested_value": current_load_following},
                )
            ] = BooleanSelector()

        if brand == "solaredge":
            schema_dict[
                vol.Optional(
                    CONF_SOLAREDGE_AC_POWER_ENTITIES,
                    default=(user_input or {}).get(
                        CONF_SOLAREDGE_AC_POWER_ENTITIES,
                        self._get_option(CONF_SOLAREDGE_AC_POWER_ENTITIES, []),
                    ),
                )
            ] = EntitySelector(EntitySelectorConfig(
                domain="sensor", device_class="power", multiple=True,
            ))
            current_rated_power_w = self._get_option(
                CONF_INVERTER_RATED_POWER_W,
                DEFAULT_SOLAREDGE_RATED_POWER_W,
            )
            schema_dict[
                vol.Required(
                    CONF_INVERTER_RATED_POWER_W,
                    default=current_rated_power_w,
                )
            ] = NumberSelector(NumberSelectorConfig(
                min=1, max=100000, step=1, unit_of_measurement="W",
                mode=NumberSelectorMode.BOX,
            ))
            # A suggested value, not a default: a default would refill a
            # cleared field, so followers could never be removed.
            schema_dict[
                vol.Optional(
                    CONF_INVERTER_FOLLOWER_UNIT_IDS,
                    description={"suggested_value": str((user_input or {}).get(
                        CONF_INVERTER_FOLLOWER_UNIT_IDS,
                        self._get_option(CONF_INVERTER_FOLLOWER_UNIT_IDS, ""),
                    ) or "")},
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))

        # Restore SOC threshold - restore inverter when battery drops below this %
        current_restore_soc = self._get_option(
            CONF_INVERTER_RESTORE_SOC, DEFAULT_INVERTER_RESTORE_SOC
        )
        schema_dict[
            vol.Optional(
                CONF_INVERTER_RESTORE_SOC,
                default=current_restore_soc,
            )
        ] = NumberSelector(NumberSelectorConfig(
            min=50, max=100, step=1, unit_of_measurement="%",
            mode=NumberSelectorMode.SLIDER,
        ))

        return self.async_show_form(
            step_id="inverter_config",
            data_schema=vol.Schema(schema_dict),
            errors=errors,
            description_placeholders={
                "brand": INVERTER_BRANDS.get(brand, brand),
            },
        )

    async def async_step_ev_charging(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step for EV Charging and OCPP configuration."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_ev_charging_sections(user_input)
            if CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT in user_input:
                try:
                    _validate_generic_charger_confirmation_timeout(
                        user_input[CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT]
                    )
                except ValueError:
                    errors[CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT] = (
                        "invalid_generic_charger_confirmation_timeout"
                    )
            try:
                vehicle_mapping = parse_tesla_ble_vehicle_mapping(
                    user_input.get(CONF_TESLA_BLE_VEHICLE_MAPPING)
                )
                prefixes = configured_ble_prefixes(user_input)
                if not set(vehicle_mapping.values()).issubset(prefixes):
                    raise TeslaBleMappingError(
                        "Every mapped BLE prefix must be configured"
                    )
            except TeslaBleMappingError:
                errors[CONF_TESLA_BLE_VEHICLE_MAPPING] = (
                    "invalid_tesla_ble_vehicle_mapping"
                )

            if not errors:
                # Store EV data for potential zaptec_cloud step
                self._ev_options_data = dict(user_input)

                # If Zaptec standalone is being newly enabled, go to credentials step
                was_standalone = self._get_option(CONF_ZAPTEC_STANDALONE_ENABLED, False)
                now_standalone = user_input.get(CONF_ZAPTEC_STANDALONE_ENABLED, False)
                has_credentials = bool(self._get_option(CONF_ZAPTEC_USERNAME, ""))

                if now_standalone and (not was_standalone or not has_credentials):
                    return await self.async_step_zaptec_cloud_options()

                return self._save_ev_options(user_input)

        # Build schema for EV and OCPP options
        current_ev_enabled = self._get_option(CONF_EV_CHARGING_ENABLED, False)
        current_ev_provider = self._get_option(CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API)
        current_tesla_ble_vehicle_mapping = (
            user_input.get(CONF_TESLA_BLE_VEHICLE_MAPPING, "")
            if user_input is not None
            else self._get_option(CONF_TESLA_BLE_VEHICLE_MAPPING, "")
        )
        current_generic_capacity = self._get_option(
            CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH, None
        )
        try:
            current_generic_confirmation_timeout = _validate_generic_charger_confirmation_timeout(
                self._get_option(
                    CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
                    DEFAULT_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
                )
            )
        except ValueError:
            current_generic_confirmation_timeout = DEFAULT_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT
        current_generic_switch_entity = _normalize_optional_entity(
            self._get_option(CONF_GENERIC_CHARGER_SWITCH_ENTITY)
        )
        current_generic_amps_entity = _normalize_optional_entity(
            self._get_option(CONF_GENERIC_CHARGER_AMPS_ENTITY)
        )
        current_generic_status_entity = _normalize_optional_entity(
            self._get_option(CONF_GENERIC_CHARGER_STATUS_ENTITY)
        )
        current_generic_power_entity = _normalize_optional_entity(
            self._get_option(CONF_GENERIC_CHARGER_POWER_ENTITY)
        )
        current_generic_soc_entity = _normalize_optional_entity(
            self._get_option(CONF_GENERIC_CHARGER_SOC_ENTITY)
        )
        current_generic_soc_entity_2 = _normalize_optional_entity(
            self._get_option(CONF_GENERIC_CHARGER_SOC_ENTITY_2)
        )

        def _ev_suggested(key: str) -> dict[str, Any] | None:
            value = _normalize_optional_entity(self._get_option(key))
            return {"suggested_value": value} if value else None

        schema_dict: dict[vol.Marker, Any] = {
            # EV Charging settings
            vol.Optional(
                CONF_EV_CHARGING_ENABLED,
                default=current_ev_enabled,
            ): BooleanSelector(),
            vol.Optional(
                CONF_EV_PROVIDER,
                default=current_ev_provider,
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in EV_PROVIDERS.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                CONF_EV_PAUSE_DURING_GRID_OUTAGE,
                default=self._get_option(
                    CONF_EV_PAUSE_DURING_GRID_OUTAGE,
                    DEFAULT_EV_PAUSE_DURING_GRID_OUTAGE,
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_EV_STOP_ALL_DURING_GRID_OUTAGE,
                default=self._get_option(
                    CONF_EV_STOP_ALL_DURING_GRID_OUTAGE,
                    DEFAULT_EV_STOP_ALL_DURING_GRID_OUTAGE,
                ),
            ): BooleanSelector(),
            vol.Optional(
                CONF_TESLA_BLE_ENTITY_PREFIX,
                default=self._get_option(
                    CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX
                ),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_TESLA_BLE_VEHICLE_MAPPING,
                default=current_tesla_ble_vehicle_mapping,
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            # OCPP settings
            vol.Optional(
                CONF_OCPP_ENABLED,
                default=self._get_option(CONF_OCPP_ENABLED, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_OCPP_PORT,
                default=self._get_option(CONF_OCPP_PORT, DEFAULT_OCPP_PORT),
            ): NumberSelector(NumberSelectorConfig(
                min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
            )),
            # Zaptec settings
            vol.Optional(
                CONF_ZAPTEC_CHARGER_ENTITY,
                description=_ev_suggested(CONF_ZAPTEC_CHARGER_ENTITY),
            ): EntitySelector(EntitySelectorConfig()),
            vol.Optional(
                CONF_ZAPTEC_INSTALLATION_ID,
                default=self._get_option(CONF_ZAPTEC_INSTALLATION_ID, ""),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            # Zaptec standalone (direct API)
            vol.Optional(
                CONF_ZAPTEC_STANDALONE_ENABLED,
                default=self._get_option(CONF_ZAPTEC_STANDALONE_ENABLED, False),
            ): BooleanSelector(),
            # Generic charger
            vol.Optional(
                CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
                default=current_generic_confirmation_timeout,
            ): NumberSelector(NumberSelectorConfig(
                min=30, max=300, step=1, unit_of_measurement="s",
                mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_GENERIC_CHARGER_ENABLED,
                default=self._get_option(CONF_GENERIC_CHARGER_ENABLED, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_GENERIC_CHARGER_SWITCH_ENTITY,
                description=(
                    {"suggested_value": current_generic_switch_entity}
                    if current_generic_switch_entity
                    else None
                ),
            ): EntitySelector(EntitySelectorConfig(domain=["switch", "input_boolean"])),
            vol.Optional(
                CONF_GENERIC_CHARGER_AMPS_ENTITY,
                description=(
                    {"suggested_value": current_generic_amps_entity}
                    if current_generic_amps_entity
                    else None
                ),
            ): EntitySelector(EntitySelectorConfig(domain=["number", "input_number"])),
            vol.Optional(
                CONF_GENERIC_CHARGER_STATUS_ENTITY,
                description=(
                    {"suggested_value": current_generic_status_entity}
                    if current_generic_status_entity
                    else None
                ),
            ): EntitySelector(EntitySelectorConfig()),
            vol.Optional(
                CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV,
                default=self._get_option(CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_GENERIC_CHARGER_POWER_ENTITY,
                description=(
                    {"suggested_value": current_generic_power_entity}
                    if current_generic_power_entity
                    else None
                ),
            ): EntitySelector(EntitySelectorConfig(domain="sensor")),
            vol.Optional(
                CONF_GENERIC_CHARGER_SOC_ENTITY,
                description=(
                    {"suggested_value": current_generic_soc_entity}
                    if current_generic_soc_entity
                    else None
                ),
            ): EntitySelector(EntitySelectorConfig(domain="sensor")),
            vol.Optional(
                CONF_GENERIC_CHARGER_SOC_ENTITY_2,
                description=(
                    {"suggested_value": current_generic_soc_entity_2}
                    if current_generic_soc_entity_2
                    else None
                ),
            ): EntitySelector(EntitySelectorConfig(domain="sensor")),
            vol.Optional(
                CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH,
                description=(
                    {"suggested_value": current_generic_capacity}
                    if current_generic_capacity is not None
                    else None
                ),
            ): NumberSelector(NumberSelectorConfig(
                min=1.0,
                max=250.0,
                step=0.1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="kWh",
            )),
            # Sigenergy EVAC/EVDC charger direct Modbus control
            vol.Optional(
                CONF_SIGENERGY_CHARGER_ENABLED,
                default=self._get_option(CONF_SIGENERGY_CHARGER_ENABLED, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_SIGENERGY_BACKUP_STOP_ENABLED,
                default=self._get_option(CONF_SIGENERGY_BACKUP_STOP_ENABLED, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_SIGENERGY_CHARGER_TYPE,
                default=self._get_option(CONF_SIGENERGY_CHARGER_TYPE, SIGENERGY_CHARGER_EVAC),
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in SIGENERGY_CHARGER_TYPES.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                CONF_SIGENERGY_CHARGER_HOST,
                default=self._get_option(
                    CONF_SIGENERGY_CHARGER_HOST,
                    self._get_option(CONF_SIGENERGY_MODBUS_HOST, ""),
                ),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Optional(
                CONF_SIGENERGY_CHARGER_PORT,
                default=self._get_option(
                    CONF_SIGENERGY_CHARGER_PORT,
                    DEFAULT_SIGENERGY_CHARGER_PORT,
                ),
            ): NumberSelector(NumberSelectorConfig(
                min=1, max=65535, step=1, mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_SIGENERGY_CHARGER_SLAVE_ID,
                default=self._get_option(
                    CONF_SIGENERGY_CHARGER_SLAVE_ID,
                    DEFAULT_SIGENERGY_CHARGER_SLAVE_ID,
                ),
            ): NumberSelector(NumberSelectorConfig(
                min=1, max=247, step=1, mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY,
                description=_ev_suggested(CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY),
            ): EntitySelector(EntitySelectorConfig(domain="number")),
            vol.Optional(
                CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY,
                description=_ev_suggested(CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY),
            ): EntitySelector(EntitySelectorConfig(domain="number")),
        }

        if self._get_option(CONF_OCPP_PORT, DEFAULT_OCPP_PORT) == DEFAULT_OCPP_PORT:
            # Legacy setting: only shown to installs that changed it.
            schema_dict = {
                marker: value for marker, value in schema_dict.items()
                if marker.schema != CONF_OCPP_PORT
            }
        values = {**dict(self.config_entry.options), **(user_input or {})}
        expanded = _ev_charging_expanded_sections(values, errors)
        grouped_schema: dict[Any, Any] = {}
        for marker, value in schema_dict.items():
            if marker.schema in _EV_CHARGING_TOP_LEVEL_FIELDS:
                grouped_schema[marker] = value
        for section_name, fields in EV_CHARGING_SECTIONS.items():
            # Each section opens with its enable toggle.
            section_schema = dict(sorted(
                (
                    (marker, value) for marker, value in schema_dict.items()
                    if marker.schema in fields
                ),
                key=lambda item: not item[0].schema.endswith("_enabled"),
            ))
            if section_schema:
                grouped_schema[vol.Required(section_name)] = section(
                    vol.Schema(section_schema),
                    {"collapsed": section_name not in expanded},
                )

        return self.async_show_form(
            step_id="ev_charging",
            data_schema=vol.Schema(grouped_schema),
            errors=errors,
        )

    async def async_step_ev_load_management(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure best-effort per-phase EV load management."""
        from .automations.ev_phase_allocator import (
            PHASE_CURRENT_FRESHNESS_SECONDS,
            PHASES,
            normalize_home_power_settings,
            validate_home_power_settings,
        )

        phase_entity_keys = tuple(f"phase_current_entity_{phase}" for phase in PHASES)

        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self.config_entry.entry_id,
            {},
        )
        store = (
            entry_data.get("automation_store")
            if isinstance(entry_data, dict)
            else None
        )
        stored_data = getattr(store, "_data", {}) or {}
        current = normalize_home_power_settings(
            stored_data.get("home_power_settings", {})
        )
        errors: dict[str, str] = {}
        error_detail: str | None = None

        # Every phase entity selector is always rendered, so an absent key means
        # the user cleared it rather than left it untouched.
        submitted = (
            {**{key: "" for key in phase_entity_keys}, **user_input}
            if user_input is not None
            else {}
        )

        if user_input is not None:
            if store is None:
                errors["base"] = "storage_unavailable"
            else:
                settings = normalize_home_power_settings(
                    {**current, **submitted}
                )
                # The allocator returns a user-facing string rather than
                # raising, so surface it as the form's placeholder detail.
                error_detail = validate_home_power_settings(settings)
                if error_detail:
                    errors["base"] = "invalid_phase_load_management"
                else:
                    stored_data["home_power_settings"] = settings
                    store._data = stored_data
                    await store.async_save()

                    from .automations.actions import (
                        reset_phase_load_management_runtime,
                    )

                    reset_phase_load_management_runtime(
                        self.hass,
                        self.config_entry.entry_id,
                        enabled=settings["phase_load_management_enabled"],
                    )
                    return self.async_create_entry(
                        title="",
                        data=dict(self.config_entry.options),
                    )

        values = {**current, **submitted}
        schema_dict: dict[vol.Marker, Any] = {
            vol.Optional(
                "phase_type",
                default=str(values.get("phase_type") or "single"),
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value="single", label="Single phase"),
                    SelectOptionDict(value="three", label="Three phase"),
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                "phase_load_management_enabled",
                default=bool(
                    values.get("phase_load_management_enabled", False)
                ),
            ): BooleanSelector(),
            vol.Optional(
                "max_grid_import_amps",
                default=float(values.get("max_grid_import_amps", 0) or 0),
            ): NumberSelector(NumberSelectorConfig(
                min=0,
                max=400,
                step=1,
                unit_of_measurement="A",
                mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                "phase_current_safety_margin_amps",
                default=float(
                    values.get("phase_current_safety_margin_amps", 2) or 0
                ),
            ): NumberSelector(NumberSelectorConfig(
                min=0,
                max=100,
                step=0.5,
                unit_of_measurement="A",
                mode=NumberSelectorMode.BOX,
            )),
            vol.Optional(
                "shared_circuit_enabled",
                default=bool(values.get("shared_circuit_enabled", False)),
            ): BooleanSelector(),
            vol.Optional(
                "shared_circuit_limit_amps",
                default=float(values.get("shared_circuit_limit_amps") or 32),
            ): NumberSelector(NumberSelectorConfig(
                min=6,
                max=400,
                step=1,
                unit_of_measurement="A",
                mode=NumberSelectorMode.BOX,
            )),
        }
        for key in phase_entity_keys:
            entity_id = str(values.get(key) or "").strip()
            schema_dict[
                vol.Optional(
                    key,
                    description=(
                        {"suggested_value": entity_id} if entity_id else None
                    ),
                )
            ] = EntitySelector(EntitySelectorConfig(domain="sensor"))

        return self.async_show_form(
            step_id="ev_load_management",
            data_schema=vol.Schema(schema_dict),
            errors=errors,
            description_placeholders={
                "validation_error": error_detail or "",
                "freshness_seconds": str(PHASE_CURRENT_FRESHNESS_SECONDS),
            },
        )

    def _save_ev_options(self, ev_input: dict[str, Any]) -> FlowResult:
        """Save EV charging options and create entry."""
        # Start with existing options to preserve any settings not in this flow
        final_data = dict(self.config_entry.options)

        # Update with options collected from earlier steps in this flow
        flow_options = getattr(self, "_final_options", {})
        final_data.update(flow_options)

        # Add EV settings
        final_data[CONF_EV_CHARGING_ENABLED] = ev_input.get(
            CONF_EV_CHARGING_ENABLED, False
        )
        final_data[CONF_EV_PROVIDER] = ev_input.get(
            CONF_EV_PROVIDER, EV_PROVIDER_FLEET_API
        )
        final_data[CONF_EV_PAUSE_DURING_GRID_OUTAGE] = ev_input.get(
            CONF_EV_PAUSE_DURING_GRID_OUTAGE, DEFAULT_EV_PAUSE_DURING_GRID_OUTAGE
        )
        final_data[CONF_EV_STOP_ALL_DURING_GRID_OUTAGE] = ev_input.get(
            CONF_EV_STOP_ALL_DURING_GRID_OUTAGE, DEFAULT_EV_STOP_ALL_DURING_GRID_OUTAGE
        )
        final_data[CONF_TESLA_BLE_ENTITY_PREFIX] = ev_input.get(
            CONF_TESLA_BLE_ENTITY_PREFIX, DEFAULT_TESLA_BLE_ENTITY_PREFIX
        )
        final_data[CONF_TESLA_BLE_VEHICLE_MAPPING] = str(
            ev_input.get(CONF_TESLA_BLE_VEHICLE_MAPPING, "") or ""
        ).strip()

        # Add OCPP settings
        final_data[CONF_OCPP_ENABLED] = ev_input.get(CONF_OCPP_ENABLED, False)
        final_data[CONF_OCPP_PORT] = ev_input.get(CONF_OCPP_PORT, DEFAULT_OCPP_PORT)

        # Add Zaptec settings
        zaptec_entity = ev_input.get(CONF_ZAPTEC_CHARGER_ENTITY, "")
        if zaptec_entity:
            final_data[CONF_ZAPTEC_CHARGER_ENTITY] = zaptec_entity
        final_data[CONF_ZAPTEC_INSTALLATION_ID] = ev_input.get(
            CONF_ZAPTEC_INSTALLATION_ID, ""
        )

        # Add Zaptec standalone settings
        final_data[CONF_ZAPTEC_STANDALONE_ENABLED] = ev_input.get(
            CONF_ZAPTEC_STANDALONE_ENABLED, False
        )
        for key in (
            CONF_ZAPTEC_USERNAME,
            CONF_ZAPTEC_PASSWORD,
            CONF_ZAPTEC_CHARGER_ID,
            CONF_ZAPTEC_INSTALLATION_ID_CLOUD,
        ):
            if key in ev_input:
                final_data[key] = ev_input[key]

        # Add Generic charger settings
        final_data[CONF_GENERIC_CHARGER_ENABLED] = ev_input.get(
            CONF_GENERIC_CHARGER_ENABLED, False
        )
        final_data[CONF_GENERIC_CHARGER_SWITCH_ENTITY] = ev_input.get(
            CONF_GENERIC_CHARGER_SWITCH_ENTITY, ""
        ).strip()
        final_data[CONF_GENERIC_CHARGER_AMPS_ENTITY] = ev_input.get(
            CONF_GENERIC_CHARGER_AMPS_ENTITY, ""
        ).strip()
        final_data[CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV] = ev_input.get(
            CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV,
            self._get_option(CONF_GENERIC_CHARGER_PRIORITISE_PRICE_LEVEL_EV, False),
        )
        final_data[CONF_GENERIC_CHARGER_STATUS_ENTITY] = ev_input.get(
            CONF_GENERIC_CHARGER_STATUS_ENTITY, ""
        ).strip()
        final_data[CONF_GENERIC_CHARGER_POWER_ENTITY] = ev_input.get(
            CONF_GENERIC_CHARGER_POWER_ENTITY, ""
        ).strip()
        final_data[CONF_GENERIC_CHARGER_SOC_ENTITY] = ev_input.get(
            CONF_GENERIC_CHARGER_SOC_ENTITY, ""
        ).strip()
        final_data[CONF_GENERIC_CHARGER_SOC_ENTITY_2] = ev_input.get(
            CONF_GENERIC_CHARGER_SOC_ENTITY_2, ""
        ).strip()
        generic_capacity = ev_input.get(CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH)
        final_data[CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT] = ev_input.get(
            CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
            self._get_option(
                CONF_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
                DEFAULT_GENERIC_CHARGER_START_CONFIRMATION_TIMEOUT,
            ),
        )
        if generic_capacity is None:
            final_data.pop(CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH, None)
        else:
            final_data[CONF_GENERIC_CHARGER_BATTERY_CAPACITY_KWH] = float(
                generic_capacity
            )

        # Add Sigenergy EV charger settings
        final_data[CONF_SIGENERGY_CHARGER_ENABLED] = ev_input.get(
            CONF_SIGENERGY_CHARGER_ENABLED, False
        )
        final_data[CONF_SIGENERGY_BACKUP_STOP_ENABLED] = ev_input.get(
            CONF_SIGENERGY_BACKUP_STOP_ENABLED, False
        )
        final_data[CONF_SIGENERGY_CHARGER_TYPE] = ev_input.get(
            CONF_SIGENERGY_CHARGER_TYPE, SIGENERGY_CHARGER_EVAC
        )
        sigenergy_charger_host = ev_input.get(CONF_SIGENERGY_CHARGER_HOST, "").strip()
        if sigenergy_charger_host:
            final_data[CONF_SIGENERGY_CHARGER_HOST] = sigenergy_charger_host
        final_data[CONF_SIGENERGY_CHARGER_PORT] = ev_input.get(
            CONF_SIGENERGY_CHARGER_PORT, DEFAULT_SIGENERGY_CHARGER_PORT
        )
        final_data[CONF_SIGENERGY_CHARGER_SLAVE_ID] = ev_input.get(
            CONF_SIGENERGY_CHARGER_SLAVE_ID, DEFAULT_SIGENERGY_CHARGER_SLAVE_ID
        )
        final_data[CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY] = ev_input.get(
            CONF_SIGENERGY_CHARGER_CHARGE_POWER_LIMIT_ENTITY, ""
        ).strip()
        final_data[CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY] = ev_input.get(
            CONF_SIGENERGY_CHARGER_DISCHARGE_POWER_LIMIT_ENTITY, ""
        ).strip()

        self._apply_legacy_data_key_removals()
        return self.async_create_entry(title="", data=final_data)

    async def async_step_zaptec_cloud_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle Zaptec Cloud API credentials in options flow."""
        errors = {}

        if user_input is not None:
            username = user_input.get(CONF_ZAPTEC_USERNAME, "")
            password = user_input.get(CONF_ZAPTEC_PASSWORD, "")

            if username and password:
                from .zaptec_api import ZaptecCloudClient

                client = ZaptecCloudClient(username, password)
                try:
                    chargers = await client.get_chargers()
                    charger = chargers[0] if chargers else {}
                    charger_id = charger.get("Id", charger.get("id"))
                    installation_id = charger.get(
                        "InstallationId", charger.get("installationId")
                    )
                    if charger_id and installation_id:
                        ev_data = getattr(self, "_ev_options_data", {})
                        ev_data[CONF_ZAPTEC_USERNAME] = username
                        ev_data[CONF_ZAPTEC_PASSWORD] = password
                        ev_data[CONF_ZAPTEC_CHARGER_ID] = charger_id
                        ev_data[CONF_ZAPTEC_INSTALLATION_ID_CLOUD] = installation_id
                        return self._save_ev_options(ev_data)
                    errors["base"] = "zaptec_installation_unavailable"
                except Exception as e:
                    errors["base"] = "zaptec_auth_failed"
                    _LOGGER.error("Zaptec Cloud connection error: %s", e)
                finally:
                    await client.close()
            else:
                errors["base"] = "zaptec_missing_credentials"

        return self.async_show_form(
            step_id="zaptec_cloud_options",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ZAPTEC_USERNAME,
                        default=self._get_option(CONF_ZAPTEC_USERNAME, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                    vol.Required(CONF_ZAPTEC_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_flow_power_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2b: Flow Power main settings (region, base rate, PEA, sync)."""
        if user_input is not None and CONF_FLOW_POWER_PLAN not in user_input:
            user_input = dict(user_input)
            try:
                selection, edit_tiers = _flow_power_form_selection(
                    user_input, self._get_option(CONF_FLOW_POWER_PLAN, None),
                )
                user_input[CONF_FLOW_POWER_PLAN] = selection
                if edit_tiers:
                    self._flow_power_pending_options = user_input
                    return await self.async_step_flow_power_custom_export()
            except (KeyError, TypeError, ValueError):
                return self.async_show_form(
                    step_id="flow_power_options",
                    data_schema=self._flow_power_options_schema(),
                    errors={"base": "invalid_flow_power_plan"},
                )
        if user_input is not None:
            update_api_key = bool(
                user_input.pop("update_flow_power_api_key", False)
            )
            user_input[CONF_FLOW_POWER_HAPPY_HOUR_END] = (
                resolve_flow_power_happy_hour_end(
                    user_input.get(CONF_FLOW_POWER_HAPPY_HOUR_END)
                )
            )

            # Store main options temporarily
            self._flow_power_main_options = user_input

            # Collect provider credentials when requested, or when KWatch was
            # selected without an existing key. Existing secrets stay hidden
            # and are preserved unless the user explicitly replaces them.
            price_source = user_input.get(CONF_FLOW_POWER_PRICE_SOURCE, "aemo")
            if _should_collect_flow_power_api_key(
                price_source,
                update_api_key,
                self._get_option(CONF_FLOWPOWER_API_KEY),
            ):
                return await self.async_step_flow_power_api_key_options()
            if price_source == "amber" and not self.config_entry.data.get(
                CONF_AMBER_API_TOKEN
            ):
                return await self.async_step_flow_power_amber_token()

            return await self.async_step_flow_power_network_options()

        return self.async_show_form(
            step_id="flow_power_options",
            data_schema=self._flow_power_options_schema(),
        )

    def _flow_power_options_schema(self) -> vol.Schema:
        """Build Flow Power options, preserving legacy entries explicitly."""
        stored_plan = self._get_option(CONF_FLOW_POWER_PLAN, None)
        try:
            selection = validate_flow_power_plan_selection(stored_plan)
        except (TypeError, ValueError):
            selection = validate_flow_power_plan_selection(None)
        schema = {
            vol.Optional(
                "flow_power_tiered_export", default=has_custom_export_tiers(selection),
            ): BooleanSelector(),
            vol.Required(
                "flow_power_plan_id",
                default=selection.plan_id,
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=value, label=label)
                    for value, label in FLOW_POWER_PLAN_IDS.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Required(
                "flow_power_plan_region",
                default=selection.region or "NSW",
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=value, label=label)
                    for value, label in FLOW_POWER_PLAN_REGIONS.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Required(
                CONF_FLOW_POWER_STATE,
                default=self._get_option(CONF_FLOW_POWER_STATE, "NSW1"),
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in FLOW_POWER_STATES.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Required(
                CONF_FLOW_POWER_PRICE_SOURCE,
                default=self._get_option(CONF_FLOW_POWER_PRICE_SOURCE, "aemo"),
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in FLOW_POWER_PRICE_SOURCES.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Required(
                CONF_FLOW_POWER_BASE_RATE,
                default=self._get_option(
                    CONF_FLOW_POWER_BASE_RATE, FLOW_POWER_DEFAULT_BASE_RATE
                ),
            ): NumberSelector(NumberSelectorConfig(
                min=0.0, max=100.0, step=0.01, unit_of_measurement=self._selector_unit(),
                mode=NumberSelectorMode.BOX,
            )),
            vol.Required(
                CONF_FLOW_POWER_EXPORT_RATE,
                default=self._get_option(
                    CONF_FLOW_POWER_EXPORT_RATE,
                    FLOW_POWER_EXPORT_RATES.get(
                        self._get_option(CONF_FLOW_POWER_STATE, "NSW1"), 0.0
                    )
                    * 100,
                ),
            ): NumberSelector(NumberSelectorConfig(
                min=0.0, max=100.0, step=0.01, unit_of_measurement=self._selector_unit(),
                mode=NumberSelectorMode.BOX,
            )),
            vol.Required(
                CONF_FLOW_POWER_HAPPY_HOUR_END,
                default=resolve_flow_power_happy_hour_end(
                    self._get_option(
                        CONF_FLOW_POWER_HAPPY_HOUR_END,
                        DEFAULT_FLOW_POWER_HAPPY_HOUR_END,
                    )
                ),
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=value, label=label)
                    for value, label in FLOW_POWER_HAPPY_HOUR_END_OPTIONS.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                CONF_PEA_ENABLED,
                default=self._get_option(CONF_PEA_ENABLED, True),
            ): BooleanSelector(),
            vol.Optional(
                CONF_AUTO_SYNC_ENABLED,
                default=self._get_option(CONF_AUTO_SYNC_ENABLED, True),
            ): BooleanSelector(),
            vol.Optional(
                "update_flow_power_api_key",
                default=False,
            ): BooleanSelector(),
        }

        return vol.Schema(schema)

    async def async_step_flow_power_custom_export(self, user_input=None) -> FlowResult:
        pending = self._flow_power_pending_options
        errors = {}
        if user_input is not None:
            try:
                selection = _flow_power_custom_export_selection(
                    pending[CONF_FLOW_POWER_PLAN], user_input,
                )
            except (KeyError, TypeError, ValueError):
                errors["base"] = "invalid_flow_power_plan"
            else:
                return await self.async_step_flow_power_options({
                    **pending, CONF_FLOW_POWER_PLAN: selection,
                })
        return self.async_show_form(
            step_id="flow_power_custom_export", errors=errors,
            data_schema=_flow_power_custom_export_schema(pending[CONF_FLOW_POWER_PLAN], user_input),
        )


    async def async_step_flow_power_amber_token(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Collect Amber API token when Flow Power user switches to Amber pricing."""
        errors: dict[str, str] = {}

        if user_input is not None:
            validation_result = await validate_amber_token(
                self.hass, user_input[CONF_AMBER_API_TOKEN]
            )

            if validation_result["success"]:
                # Store token in config entry data
                new_data = {**self.config_entry.data}
                new_data[CONF_AMBER_API_TOKEN] = user_input[CONF_AMBER_API_TOKEN]
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )
                return await self.async_step_flow_power_network_options()
            else:
                errors["base"] = validation_result.get("error", "unknown")

        return self.async_show_form(
            step_id="flow_power_amber_token",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AMBER_API_TOKEN): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders={
                "amber_url": "https://app.amber.com.au/developers",
            },
        )

    async def async_step_flow_power_api_key_options(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Collect Flow Power KWatch API key from the options flow."""
        errors: dict[str, str] = {}

        if user_input is not None:
            api_key = user_input.get(CONF_FLOWPOWER_API_KEY, "")
            region = self._flow_power_main_options.get(
                CONF_FLOW_POWER_STATE,
                self._get_option(CONF_FLOW_POWER_STATE, "NSW1"),
            )
            validation_result = await validate_flow_power_api_key(
                self.hass,
                api_key,
                region,
            )
            if validation_result["success"]:
                self._flow_power_main_options[CONF_FLOWPOWER_API_KEY] = api_key
                self._remove_legacy_data_keys((CONF_FLOWPOWER_API_KEY,))
                self._flow_power_sites = validation_result.get("sites", [])
                if len(self._flow_power_sites) == 1:
                    site = self._flow_power_sites[0]
                    self._flow_power_main_options[CONF_FLOWPOWER_NMI] = site["nmi"]
                    await _prefill_flow_power_network_tariff(
                        self.hass,
                        self._flow_power_main_options,
                        site,
                    )
                    return await self._async_route_after_flow_power_api_key()
                if self._flow_power_sites:
                    return await self.async_step_flow_power_site_options()
                return await self._async_route_after_flow_power_api_key()
            errors["base"] = validation_result.get("error", "cannot_connect")

        return self.async_show_form(
            step_id="flow_power_api_key_options",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FLOWPOWER_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_flow_power_site_options(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> FlowResult:
        """Select Flow Power KWatch site in the options flow."""
        sites = getattr(self, "_flow_power_sites", [])
        errors: dict[str, str] = {}

        if user_input is not None:
            selected_nmi = user_input.get(CONF_FLOWPOWER_NMI)
            site = next((item for item in sites if item.get("nmi") == selected_nmi), None)
            if site:
                self._flow_power_main_options[CONF_FLOWPOWER_NMI] = selected_nmi
                await _prefill_flow_power_network_tariff(
                    self.hass,
                    self._flow_power_main_options,
                    site,
                )
                return await self._async_route_after_flow_power_api_key()
            errors["base"] = "invalid_site"

        return self.async_show_form(
            step_id="flow_power_site_options",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_FLOWPOWER_NMI): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=site["nmi"],
                                    label=_flow_power_site_label(site),
                                )
                                for site in sites
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def _async_route_after_flow_power_api_key(self) -> FlowResult:
        """Continue after Flow Power key replacement and collect Amber if needed."""
        price_source = self._flow_power_main_options.get(
            CONF_FLOW_POWER_PRICE_SOURCE,
            self._get_option(CONF_FLOW_POWER_PRICE_SOURCE, "aemo"),
        )
        if price_source == "amber" and not self.config_entry.data.get(
            CONF_AMBER_API_TOKEN
        ):
            return await self.async_step_flow_power_amber_token()
        return await self.async_step_flow_power_network_options()

    async def async_step_flow_power_network_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2b-2: Flow Power network tariff & advanced settings."""
        if user_input is not None:
            # Parse combined network:tariff_code selection
            combined = user_input.pop("fp_network_tariff_combined", "")
            if combined and ":" in combined:
                fp_network, fp_tariff_code = combined.split(":", 1)
                user_input[CONF_FP_NETWORK] = fp_network
                user_input[CONF_FP_TARIFF_CODE] = fp_tariff_code
                api_name = NETWORK_API_NAME.get(fp_network, fp_network.lower())
                user_input[CONF_NETWORK_DISTRIBUTOR] = api_name
                user_input[CONF_NETWORK_TARIFF_CODE] = fp_tariff_code
            else:
                user_input[CONF_FP_NETWORK] = ""
                user_input[CONF_FP_TARIFF_CODE] = ""
                user_input.pop(CONF_NETWORK_DISTRIBUTOR, None)
                user_input.pop(CONF_NETWORK_TARIFF_CODE, None)

            # 0 is sentinel for "not set" — store None so auto-calculation kicks in
            if not user_input.get(CONF_FP_TWAP_OVERRIDE):
                user_input[CONF_FP_TWAP_OVERRIDE] = None
            if not user_input.get(CONF_PEA_CUSTOM_VALUE):
                user_input[CONF_PEA_CUSTOM_VALUE] = None

            # Merge main options from previous step with network/advanced options
            merged = {**self._flow_power_main_options, **user_input}
            self._flow_power_main_options = {}

            merged[CONF_ELECTRICITY_PROVIDER] = "flow_power"
            self._amber_options = merged
            return await self.async_step_demand_charge_options()

        pending_main = getattr(self, "_flow_power_main_options", {})
        current_region = pending_main.get(
            CONF_FLOW_POWER_STATE,
            self._get_option(CONF_FLOW_POWER_STATE, "NSW1"),
        )
        default_markup = DEFAULT_FP_AMBER_MARKUP.get(current_region, 4.0)

        # Build combined network+tariff dropdown for the region — all options in one pass
        from .tariff_utils import get_tariff_codes_for_network
        region_network_names = REGION_NETWORKS.get(current_region, [])
        fp_combined_options: dict[str, str] = {"": "None (use simple formula)"}
        for network_name in region_network_names:
            codes = await self.hass.async_add_executor_job(
                get_tariff_codes_for_network, network_name
            )
            for code, desc in codes.items():
                fp_combined_options[f"{network_name}:{code}"] = f"{network_name} — {desc}"

        # Reconstruct current stored selection as combined key
        stored_network = pending_main.get(
            CONF_FP_NETWORK,
            self._get_option(CONF_FP_NETWORK, ""),
        )
        stored_tariff = pending_main.get(
            CONF_FP_TARIFF_CODE,
            self._get_option(CONF_FP_TARIFF_CODE, ""),
        )
        current_combined = f"{stored_network}:{stored_tariff}" if (stored_network and stored_tariff) else ""
        if current_combined not in fp_combined_options:
            current_combined = ""

        valid_hours = {f"{h:02d}:00" for h in range(24)}
        hour_options = [SelectOptionDict(value="", label="—")] + [
            SelectOptionDict(value=f"{h:02d}:00", label=f"{h:02d}:00")
            for h in range(24)
        ]

        return self.async_show_form(
            step_id="flow_power_network_options",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "fp_network_tariff_combined",
                        default=current_combined,
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in fp_combined_options.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_FP_TWAP_OVERRIDE,
                        default=self._get_option(CONF_FP_TWAP_OVERRIDE, None) or 0.0,
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=50.0, step=0.01, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_FP_BILLING_DAY,
                        default=self._get_option(CONF_FP_BILLING_DAY, 1) or 1,
                    ): NumberSelector(NumberSelectorConfig(
                        min=1, max=28, step=1, unit_of_measurement="day",
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_FP_AMBER_MARKUP,
                        default=self._get_option(CONF_FP_AMBER_MARKUP, None) or default_markup,
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=20.0, step=0.01, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_PEA_CUSTOM_VALUE,
                        default=self._get_option(CONF_PEA_CUSTOM_VALUE, None) or 0.0,
                    ): NumberSelector(NumberSelectorConfig(
                        min=-50.0, max=50.0, step=0.01, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_NETWORK_USE_MANUAL_RATES,
                        default=self._get_option(CONF_NETWORK_USE_MANUAL_RATES, False),
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_NETWORK_TARIFF_TYPE,
                        default=self._get_option(CONF_NETWORK_TARIFF_TYPE, "flat"),
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in NETWORK_TARIFF_TYPES.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_NETWORK_FLAT_RATE,
                        default=self._get_option(CONF_NETWORK_FLAT_RATE, 8.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=50.0, step=0.01, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_NETWORK_PEAK_RATE,
                        default=self._get_option(CONF_NETWORK_PEAK_RATE, 15.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=50.0, step=0.01, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_NETWORK_SHOULDER_RATE,
                        default=self._get_option(CONF_NETWORK_SHOULDER_RATE, 5.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=50.0, step=0.01, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_NETWORK_OFFPEAK_RATE,
                        default=self._get_option(CONF_NETWORK_OFFPEAK_RATE, 2.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=50.0, step=0.01, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_NETWORK_PEAK_START,
                        default=self._get_option(CONF_NETWORK_PEAK_START, "16:00") if self._get_option(CONF_NETWORK_PEAK_START, "16:00") in valid_hours else "16:00",
                    ): SelectSelector(SelectSelectorConfig(
                        options=hour_options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_NETWORK_PEAK_END,
                        default=self._get_option(CONF_NETWORK_PEAK_END, "21:00") if self._get_option(CONF_NETWORK_PEAK_END, "21:00") in valid_hours else "21:00",
                    ): SelectSelector(SelectSelectorConfig(
                        options=hour_options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_NETWORK_OFFPEAK_START,
                        default=self._get_option(CONF_NETWORK_OFFPEAK_START, "10:00") if self._get_option(CONF_NETWORK_OFFPEAK_START, "10:00") in valid_hours else "10:00",
                    ): SelectSelector(SelectSelectorConfig(
                        options=hour_options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_NETWORK_OFFPEAK_END,
                        default=self._get_option(CONF_NETWORK_OFFPEAK_END, "15:00") if self._get_option(CONF_NETWORK_OFFPEAK_END, "15:00") in valid_hours else "15:00",
                    ): SelectSelector(SelectSelectorConfig(
                        options=hour_options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Optional(
                        CONF_NETWORK_OTHER_FEES,
                        default=self._get_option(CONF_NETWORK_OTHER_FEES, 1.5),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=20.0, step=0.01, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_NETWORK_INCLUDE_GST,
                        default=self._get_option(CONF_NETWORK_INCLUDE_GST, True),
                    ): BooleanSelector(),
                }
            ),
        )

    async def async_step_globird_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2c: Globird specific options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if not errors:
                # Add provider to the data
                user_input[CONF_ELECTRICITY_PROVIDER] = getattr(
                    self,
                    "_provider",
                    self._get_option(CONF_ELECTRICITY_PROVIDER, "globird"),
                )

                # If spike not enabled, ensure region/threshold don't cause issues
                if not user_input.get(CONF_AEMO_SPIKE_ENABLED, False):
                    user_input.pop(CONF_AEMO_REGION, None)
                    user_input.pop(CONF_AEMO_SPIKE_THRESHOLD, None)

                if user_input.get(CONF_GLOBIRD_PLAN) != GLOBIRD_PLAN_ZEROHERO_CUSTOM:
                    for key in (
                        CONF_GLOBIRD_ZEROHERO_START,
                        CONF_GLOBIRD_ZEROHERO_END,
                        CONF_GLOBIRD_ZEROHERO_EXPORT_CAP_KWH,
                        CONF_GLOBIRD_ZEROHERO_SUPER_EXPORT_RATE,
                        CONF_GLOBIRD_ZEROHERO_CREDIT_AMOUNT,
                        CONF_GLOBIRD_ZEROHERO_IMPORT_LIMIT_KW,
                        CONF_GLOBIRD_ZEROCHARGE_START,
                        CONF_GLOBIRD_ZEROCHARGE_END,
                        CONF_GLOBIRD_ZEROCHARGE_IMPORT_CAP_KWH,
                    ):
                        user_input.pop(key, None)

                # Manual FOUR4FREE always continues to the account-specific
                # tariff editor. Other plans retain the optional editor toggle.
                configure_custom_tariff = user_input.pop(
                    "configure_custom_tariff", False
                )
                self._globird_configure_custom_tariff = (
                    user_input.get(CONF_GLOBIRD_PLAN)
                    == GLOBIRD_PLAN_FOUR4FREE_CUSTOM
                    or configure_custom_tariff
                )

                # Store options and route accordingly
                self._amber_options = user_input

                return await self._route_after_globird_portal_options()

        # Build region choices for AEMO
        region_choices = {"": "Select Region..."}
        region_choices.update(AEMO_REGIONS)

        is_tesla = (
            self.config_entry.data.get(CONF_BATTERY_SYSTEM, BATTERY_SYSTEM_TESLA)
            == BATTERY_SYSTEM_TESLA
        )

        current_globird_settings = dict(self.config_entry.data or {})
        current_globird_settings.update(self.config_entry.options or {})
        runtime_tariff = (
            self.hass.data.get(DOMAIN, {})
            .get(self.config_entry.entry_id, {})
            .get("tariff_schedule")
        )
        resolved_globird_plan = zerohero_plan_from_entry(
            self.config_entry,
            runtime_tariff,
        )
        configured_globird_plan = current_globird_settings.get(CONF_GLOBIRD_PLAN)
        if (
            configured_globird_plan != GLOBIRD_PLAN_FOUR4FREE_CUSTOM
            and resolved_globird_plan != GLOBIRD_PLAN_NOT_ZEROHERO
        ):
            current_globird_settings[CONF_GLOBIRD_PLAN] = resolved_globird_plan
        schema_fields: dict[Any, Any] = dict(
            self._globird_plan_schema(current_globird_settings).schema
        )
        schema_fields.update({
            vol.Optional(
                CONF_AEMO_SPIKE_ENABLED,
                default=self._get_option(CONF_AEMO_SPIKE_ENABLED, False),
            ): BooleanSelector(),
            vol.Optional(
                CONF_AEMO_REGION,
                default=self._get_option(CONF_AEMO_REGION, ""),
            ): SelectSelector(SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=k, label=v)
                    for k, v in region_choices.items()
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(
                CONF_AEMO_SPIKE_THRESHOLD,
                default=self._get_option(CONF_AEMO_SPIKE_THRESHOLD, 3000.0),
            ): NumberSelector(NumberSelectorConfig(
                min=0.0, max=20000.0, step=1.0, unit_of_measurement=self._selector_unit("market_rate"),
                mode=NumberSelectorMode.BOX,
            )),
        })

        # Automatic mode can use Tesla or another complete imported schedule.
        # Manual mode always routes to PowerSync's account-specific tariff editor.
        if not is_tesla:
            schema_fields[
                vol.Optional(
                    "configure_custom_tariff",
                    default=(
                        current_globird_settings.get(CONF_GLOBIRD_PLAN)
                        == GLOBIRD_PLAN_FOUR4FREE_CUSTOM
                    ),
                )
            ] = BooleanSelector()
            tariff_hint = (
                "For FOUR4FREE, choose automatic only when PowerSync already receives "
                "a complete account tariff schedule. Otherwise choose manual/custom "
                "and enter the exact rates and periods from your GloBird Welcome Pack. "
                "These rates drive price sensors, battery optimisation, and EV charging. "
                "For ZeroHero, enter the base feed-in tariff here; PowerSync models its "
                "capped Super Export bonus separately."
            )
        else:
            tariff_hint = (
                "Tesla Powerwall detected: FOUR4FREE automatic reads the tariff "
                "already stored on your Powerwall. Choose manual/custom to override it "
                "with the exact rates and periods from your GloBird Welcome Pack. "
                "Set the correct tariff in the Tesla app before using automatic mode. "
                "After changing the Tesla tariff, restart Home Assistant or reload "
                "PowerSync so the scheduler refreshes its cached baseline. Select "
                "your ZeroHero plan here so PowerSync can model the export cap and "
                "no-import credit on top of the Tesla tariff."
            )

        return self.async_show_form(
            step_id="globird_options",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={
                "tariff_hint": tariff_hint,
            },
        )

    async def _route_after_globird_portal_options(self) -> FlowResult:
        """Continue the GloBird options flow after the portal section."""
        configure_tariff = getattr(self, "_globird_configure_custom_tariff", False)
        self._globird_configure_custom_tariff = False
        if configure_tariff:
            return await self.async_step_custom_tariff_options()
        return await self.async_step_demand_charge_options()

    async def async_step_globird_portal_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Dedicated GloBird portal account section (options flow)."""
        if user_input is not None:
            if user_input.get("connect_globird_portal", True):
                return await self.async_step_globird_portal_login_options()
            return self.async_create_entry(
                title="", data=dict(self.config_entry.options)
            )

        return self.async_show_form(
            step_id="globird_portal_options",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "connect_globird_portal", default=True
                    ): BooleanSelector(),
                }
            ),
        )

    async def async_step_globird_portal_login_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Authenticate with the GloBird portal from options."""
        errors: dict[str, str] = {}
        current = {**self.config_entry.data, **self.config_entry.options}

        if user_input is not None:
            email = (user_input.get(CONF_GLOBIRD_EMAIL) or "").strip()
            password = user_input.get(CONF_GLOBIRD_PASSWORD) or ""
            password_for_validation = password or current.get(CONF_GLOBIRD_PASSWORD, "")
            if email and password_for_validation:
                error = await _validate_globird_credentials(
                    email, password_for_validation
                )
                if error is None:
                    return self._save_and_finish(
                        {
                            CONF_GLOBIRD_EMAIL: email,
                            CONF_GLOBIRD_PASSWORD: password_for_validation,
                        }
                    )
                errors["base"] = error
            else:
                errors["base"] = "invalid_globird_auth"

        return self.async_show_form(
            step_id="globird_portal_login_options",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_GLOBIRD_EMAIL,
                        default=current.get(CONF_GLOBIRD_EMAIL, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
                    vol.Optional(CONF_GLOBIRD_PASSWORD): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_tesla_electric_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose or change the network for the Tesla Electric plan."""
        if user_input is not None:
            self._tesla_electric_network = user_input[tesla_electric.CONF_NETWORK]
            return await self.async_step_tesla_electric_plan_options()
        return self.async_show_form(
            step_id="tesla_electric_options",
            data_schema=_tesla_electric_network_schema(
                self._get_option(tesla_electric.CONF_NETWORK)
            ),
        )

    async def async_step_tesla_electric_plan_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Edit the plan's rates."""
        errors: dict[str, str] = {}
        network = self._tesla_electric_network
        already_active = (
            self._get_option(CONF_ELECTRICITY_PROVIDER) == tesla_electric.PROVIDER
        )
        values = _tesla_electric_plan_defaults(network)
        if already_active:
            if network == self._get_option(tesla_electric.CONF_NETWORK):
                values = {key: self._get_option(key) for key in values}
        if user_input is not None:
            settings = _tesla_electric_settings(network, user_input)
            errors = tesla_electric.validate_plan(settings)
            if not errors:
                if not self._get_option(CONF_MONITORING_MODE, False):
                    # Release the battery before monitoring mode takes effect.
                    try:
                        await async_prepare_monitoring_handoff(self.hass, self.config_entry)
                        self.hass.config_entries.async_update_entry(
                            self.config_entry,
                            options={**self.config_entry.options, CONF_MONITORING_MODE: True},
                        )
                    finally:
                        finish_monitoring_handoff(self.hass, self.config_entry)
                self._amber_options = settings
                return await self.async_step_demand_charge_options()
            values = user_input
        return self.async_show_form(
            step_id="tesla_electric_plan_options",
            data_schema=_tesla_electric_plan_schema(
                values, self._selector_unit(), self._selector_unit("daily")
            ),
            errors=errors,
        )

    async def async_step_localvolts_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2e: Localvolts specific options."""
        errors: dict[str, str] = {}
        current_region = self._get_option(CONF_AEMO_REGION)

        if user_input is not None:
            api_key = user_input.get(CONF_LOCALVOLTS_API_KEY, "")
            partner_id = user_input.get(CONF_LOCALVOLTS_PARTNER_ID, "")
            nmi = user_input.get(CONF_LOCALVOLTS_NMI, "")

            # Validate if credentials changed
            if api_key and partner_id and nmi:
                validation = await validate_localvolts_credentials(
                    self.hass, api_key, partner_id, nmi
                )
                if not validation["success"]:
                    errors["base"] = validation.get("error", "cannot_connect")

            if not errors:
                self._amber_options = {
                    CONF_ELECTRICITY_PROVIDER: "localvolts",
                    CONF_LOCALVOLTS_API_KEY: api_key,
                    CONF_LOCALVOLTS_PARTNER_ID: partner_id,
                    CONF_LOCALVOLTS_NMI: nmi,
                    CONF_AEMO_REGION: user_input.get(
                        CONF_AEMO_REGION, current_region
                    ),
                    CONF_AUTO_SYNC_ENABLED: user_input.get(
                        CONF_AUTO_SYNC_ENABLED, True
                    ),
                    CONF_BATTERY_CURTAILMENT_ENABLED: user_input.get(
                        CONF_BATTERY_CURTAILMENT_ENABLED, False
                    ),
                }
                return await self.async_step_demand_charge_options()

        current_api_key = self.config_entry.data.get(CONF_LOCALVOLTS_API_KEY, "")
        current_partner_id = self.config_entry.data.get(CONF_LOCALVOLTS_PARTNER_ID, "")
        current_nmi = self.config_entry.data.get(CONF_LOCALVOLTS_NMI, "")
        current_auto_sync = self._get_option(CONF_AUTO_SYNC_ENABLED, True)
        current_curtailment = self._get_option(CONF_BATTERY_CURTAILMENT_ENABLED, False)

        return self.async_show_form(
            step_id="localvolts_options",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_LOCALVOLTS_API_KEY, default=current_api_key
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                    vol.Required(
                        CONF_LOCALVOLTS_PARTNER_ID, default=current_partner_id
                    ): TextSelector(),
                    vol.Required(
                        CONF_LOCALVOLTS_NMI, default=current_nmi
                    ): TextSelector(),
                    vol.Required(
                        CONF_AEMO_REGION,
                        default=(
                            current_region if current_region in AEMO_REGIONS else vol.UNDEFINED
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=key, label=label)
                                for key, label in AEMO_REGIONS.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_AUTO_SYNC_ENABLED, default=current_auto_sync
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_BATTERY_CURTAILMENT_ENABLED, default=current_curtailment
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
        )

    async def async_step_epex_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2f: EPEX Day-Ahead (EU) specific options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            region = user_input.get(CONF_EPEX_REGION, "DE")
            surcharge = user_input.get(CONF_EPEX_SURCHARGE, 0.0)
            tax_percent = user_input.get(CONF_EPEX_TAX_PERCENT, 0.0)
            export_rate = user_input.get(CONF_EPEX_EXPORT_RATE, 0.0)
            export_source = user_input.get(
                CONF_EPEX_EXPORT_SOURCE, EPEX_EXPORT_SOURCE_FIXED_RATE
            )
            import_price_entity = _normalize_optional_entity(
                user_input.get(CONF_EPEX_IMPORT_PRICE_ENTITY)
            )
            export_price_entity = _normalize_optional_entity(
                user_input.get(CONF_EPEX_EXPORT_PRICE_ENTITY)
            )

            # Validate by fetching prices
            try:
                from .epex_api import EPEXAPIClient

                client = EPEXAPIClient(async_get_clientsession(self.hass))
                valid = await client.validate_region(region)

                if not valid:
                    errors["base"] = "no_prices"
            except Exception as err:
                errors["base"] = "cannot_connect"
                _LOGGER.exception("Error validating EPEX region: %s", err)

            if not errors:
                self._amber_options = {
                    CONF_ELECTRICITY_PROVIDER: "epex",
                    CONF_EPEX_REGION: region,
                    CONF_EPEX_SURCHARGE: surcharge,
                    CONF_EPEX_TAX_PERCENT: tax_percent,
                    CONF_EPEX_EXPORT_RATE: export_rate,
                    CONF_EPEX_EXPORT_SOURCE: export_source,
                    CONF_AUTO_SYNC_ENABLED: user_input.get(
                        CONF_AUTO_SYNC_ENABLED, True
                    ),
                    CONF_BATTERY_CURTAILMENT_ENABLED: user_input.get(
                        CONF_BATTERY_CURTAILMENT_ENABLED, False
                    ),
                }
                if import_price_entity:
                    self._amber_options[CONF_EPEX_IMPORT_PRICE_ENTITY] = (
                        import_price_entity
                    )
                else:
                    self._amber_options[CONF_EPEX_IMPORT_PRICE_ENTITY] = None
                if export_price_entity:
                    self._amber_options[CONF_EPEX_EXPORT_PRICE_ENTITY] = export_price_entity
                else:
                    self._amber_options[CONF_EPEX_EXPORT_PRICE_ENTITY] = None
                return await self.async_step_demand_charge_options()

        current_region = self._get_option(CONF_EPEX_REGION, "DE")
        current_surcharge = self._get_option(CONF_EPEX_SURCHARGE, 0.0)
        current_tax = self._get_option(CONF_EPEX_TAX_PERCENT, 0.0)
        current_export = self._get_option(CONF_EPEX_EXPORT_RATE, 0.0)
        current_export_source = self._get_option(
            CONF_EPEX_EXPORT_SOURCE, EPEX_EXPORT_SOURCE_FIXED_RATE
        )
        current_import_price_entity = _normalize_optional_entity(
            self._get_option(CONF_EPEX_IMPORT_PRICE_ENTITY, None)
        )
        current_export_price_entity = _normalize_optional_entity(
            self._get_option(CONF_EPEX_EXPORT_PRICE_ENTITY, None)
        )

        return self.async_show_form(
            step_id="epex_options",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EPEX_REGION, default=current_region): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in EPEX_REGIONS.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_EPEX_SURCHARGE, default=current_surcharge
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=100.0, step=0.01, unit_of_measurement="ct/kWh",
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_EPEX_TAX_PERCENT, default=current_tax
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=100.0, step=0.1, unit_of_measurement="%",
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Optional(
                        CONF_EPEX_EXPORT_RATE, default=current_export
                    ): NumberSelector(NumberSelectorConfig(
                        min=0.0, max=100.0, step=0.01, unit_of_measurement="ct/kWh",
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_EPEX_EXPORT_SOURCE,
                        default=current_export_source,
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=key, label=label)
                                for key, label in EPEX_EXPORT_SOURCES.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_EPEX_IMPORT_PRICE_ENTITY,
                        description=(
                            {"suggested_value": current_import_price_entity}
                            if current_import_price_entity
                            else None
                        ),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Optional(
                        CONF_EPEX_EXPORT_PRICE_ENTITY,
                        description=(
                            {"suggested_value": current_export_price_entity}
                            if current_export_price_entity
                            else None
                        ),
                    ): EntitySelector(EntitySelectorConfig(domain="sensor")),
                    vol.Optional(
                        CONF_AUTO_SYNC_ENABLED,
                        default=self._get_option(CONF_AUTO_SYNC_ENABLED, True),
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_BATTERY_CURTAILMENT_ENABLED,
                        default=self._get_option(
                            CONF_BATTERY_CURTAILMENT_ENABLED, False
                        ),
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
        )

    async def async_step_octopus_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2d: Octopus Energy UK specific options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Build tariff code from product + region
            product_key = user_input.get(CONF_OCTOPUS_PRODUCT, "agile")
            region = user_input.get(CONF_OCTOPUS_REGION, "C")

            # Map product selection to actual product codes
            product_code = OCTOPUS_PRODUCT_CODES.get(
                product_key, OCTOPUS_PRODUCT_CODES["agile"]
            )

            # Validate by fetching current prices
            try:
                from .octopus_api import OctopusAPIClient

                client = OctopusAPIClient(async_get_clientsession(self.hass))

                # Dynamically discover current Tracker product code
                if product_key == "tracker":
                    try:
                        discovered = await client.discover_tracker_product()
                        if discovered:
                            product_code = discovered
                    except Exception:
                        pass  # Fall back to hardcoded

                tariff_code = f"E-1R-{product_code}-{region}"

                # Get export product/tariff codes if available
                export_product_code = OCTOPUS_EXPORT_PRODUCT_CODES.get(product_key)
                export_tariff_code = (
                    f"E-1R-{export_product_code}-{region}"
                    if export_product_code
                    else None
                )

                from .octopus_bridge import read_snapshot
                selected_source = read_snapshot(self.hass, user_input) if user_input.get("octopus_import_meter") else None
                if selected_source:
                    tariff_code = selected_source.get("tariff_code") or tariff_code
                    product_code = selected_source.get("product_code") or product_code
                    rates = selected_source["forecast"]
                else:
                    rates = await client.get_current_rates(product_code, tariff_code, page_size=5)

                if not rates:
                    errors["base"] = "no_prices"
                    _LOGGER.error(
                        "No Octopus prices found for tariff %s in region %s",
                        tariff_code,
                        region,
                    )
            except Exception as err:
                errors["base"] = "cannot_connect"
                _LOGGER.exception("Error validating Octopus tariff: %s", err)

            if not errors:
                # Store Octopus options
                self._amber_options = {
                    CONF_ELECTRICITY_PROVIDER: "octopus",
                    CONF_OCTOPUS_PRODUCT: product_key,
                    CONF_OCTOPUS_REGION: region,
                    **{key: user_input[key] for key in ("octopus_import_meter", "octopus_export_meter") if key in user_input},
                    CONF_OCTOPUS_PRODUCT_CODE: product_code,
                    CONF_OCTOPUS_TARIFF_CODE: tariff_code,
                    CONF_OCTOPUS_EXPORT_PRODUCT_CODE: export_product_code,
                    CONF_OCTOPUS_EXPORT_TARIFF_CODE: export_tariff_code,
                    CONF_AUTO_SYNC_ENABLED: user_input.get(
                        CONF_AUTO_SYNC_ENABLED, True
                    ),
                    CONF_BATTERY_CURTAILMENT_ENABLED: user_input.get(
                        CONF_BATTERY_CURTAILMENT_ENABLED, False
                    ),
                }

                _LOGGER.info(
                    "Octopus options validated: product=%s, tariff=%s, region=%s",
                    product_code,
                    tariff_code,
                    region,
                )

                # Continue to saving sessions options
                return await self.async_step_octopus_saving_sessions_options()

        # Get current values
        current_product = self._get_option(CONF_OCTOPUS_PRODUCT, "agile")
        current_region = self._get_option(CONF_OCTOPUS_REGION, "C")

        return self.async_show_form(
            step_id="octopus_options",
            data_schema=vol.Schema(
                {
                    **_octopus_source_fields(self.hass, {**self.config_entry.data, **self.config_entry.options} if hasattr(self, "config_entry") else {}),
                    vol.Required(CONF_OCTOPUS_PRODUCT, default=current_product): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in OCTOPUS_PRODUCTS.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(CONF_OCTOPUS_REGION, default=current_region): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=k, label=v)
                                for k, v in OCTOPUS_GSP_REGIONS.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(
                        CONF_AUTO_SYNC_ENABLED,
                        default=self._get_option(CONF_AUTO_SYNC_ENABLED, True),
                    ): BooleanSelector(),
                    vol.Optional(
                        CONF_BATTERY_CURTAILMENT_ENABLED,
                        default=self._get_option(
                            CONF_BATTERY_CURTAILMENT_ENABLED, False
                        ),
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={
                "octopus_url": "https://octopus.energy/smart/agile/",
            },
        )


    async def async_step_octopus_saving_sessions_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure Octopus Saving Sessions options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            if user_input.get(CONF_OCTOPUS_SAVING_SESSIONS_ENABLED):
                source = user_input.get(CONF_OCTOPUS_SAVING_SESSIONS_SOURCE, "direct")

                if source == "direct":
                    api_key = user_input.get(CONF_OCTOPUS_API_KEY, "")
                    account = user_input.get(CONF_OCTOPUS_ACCOUNT_NUMBER, "")
                    if not api_key or not account:
                        errors["base"] = "missing_credentials"
                    else:
                        try:
                            from .octopus_sessions import OctopusSavingSessionsClient

                            session = async_get_clientsession(self.hass)
                            client = OctopusSavingSessionsClient(
                                session, api_key, account
                            )
                            authed = await client.authenticate()
                            if not authed:
                                errors["base"] = "invalid_auth"
                        except Exception:
                            errors["base"] = "cannot_connect"

            if not errors:
                # Store saving session options in _amber_options (merged with Octopus tariff)
                self._amber_options.update(
                    {
                        CONF_OCTOPUS_SAVING_SESSIONS_ENABLED: user_input.get(
                            CONF_OCTOPUS_SAVING_SESSIONS_ENABLED, False
                        ),
                        CONF_OCTOPUS_SAVING_SESSIONS_SOURCE: user_input.get(
                            CONF_OCTOPUS_SAVING_SESSIONS_SOURCE, "direct"
                        ),
                        CONF_OCTOPUS_API_KEY: user_input.get(CONF_OCTOPUS_API_KEY, ""),
                        CONF_OCTOPUS_ACCOUNT_NUMBER: user_input.get(
                            CONF_OCTOPUS_ACCOUNT_NUMBER, ""
                        ),
                        CONF_OCTOPUS_SAVING_SESSIONS_ENTITY: user_input.get(
                            CONF_OCTOPUS_SAVING_SESSIONS_ENTITY, ""
                        ),
                        CONF_OCTOPUS_SAVING_SESSIONS_AUTO_JOIN: user_input.get(
                            CONF_OCTOPUS_SAVING_SESSIONS_AUTO_JOIN, True
                        ),
                    }
                )
                return await self.async_step_demand_charge_options()

        # Get current values
        current_enabled = self._get_option(CONF_OCTOPUS_SAVING_SESSIONS_ENABLED, False)
        current_source = self._get_option(CONF_OCTOPUS_SAVING_SESSIONS_SOURCE, "direct")
        current_api_key = self._get_option(CONF_OCTOPUS_API_KEY, "")
        current_account = self._get_option(CONF_OCTOPUS_ACCOUNT_NUMBER, "")
        current_entity = self._get_option(CONF_OCTOPUS_SAVING_SESSIONS_ENTITY, "")
        current_auto_join = self._get_option(
            CONF_OCTOPUS_SAVING_SESSIONS_AUTO_JOIN, True
        )

        saving_session_sources = {
            "direct": "Direct (Octopus API key)",
            "entity": "Bottlecap Dave integration",
        }

        data_schema = vol.Schema(
            {
                vol.Optional(
                    CONF_OCTOPUS_SAVING_SESSIONS_ENABLED, default=current_enabled
                ): BooleanSelector(),
                vol.Optional(
                    CONF_OCTOPUS_SAVING_SESSIONS_SOURCE, default=current_source
                ): SelectSelector(SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in saving_session_sources.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )),
                vol.Optional(CONF_OCTOPUS_API_KEY, default=current_api_key): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(CONF_OCTOPUS_ACCOUNT_NUMBER, default=current_account): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
                vol.Optional(
                    CONF_OCTOPUS_SAVING_SESSIONS_ENTITY, default=current_entity
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Optional(
                    CONF_OCTOPUS_SAVING_SESSIONS_AUTO_JOIN, default=current_auto_join
                ): BooleanSelector(),
            }
        )

        return self.async_show_form(
            step_id="octopus_saving_sessions_options",
            data_schema=data_schema,
            errors=errors,
        )

    async def async_step_nz_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2e: NZ electricity provider options."""
        if user_input is not None:
            # Add provider to the data
            user_input[CONF_ELECTRICITY_PROVIDER] = "nz"

            retailer = user_input.get(
                CONF_NZ_RETAILER, self._get_option(CONF_NZ_RETAILER, "nz_custom")
            )
            peak_rate = user_input.get(CONF_NZ_PEAK_RATE, 40.0)
            shoulder_rate = user_input.get(CONF_NZ_SHOULDER_RATE, 25.0)
            offpeak_rate = user_input.get(CONF_NZ_OFFPEAK_RATE, 15.0)
            peak_export = user_input.get(CONF_NZ_PEAK_EXPORT, 8.0)
            offpeak_export = user_input.get(CONF_NZ_OFFPEAK_EXPORT, 8.0)

            # Load TOU periods from the selected retailer template
            from .tariff_templates import (
                get_nz_template,
                NZ_WEEKDAY_PEAK,
                NZ_WEEKDAY_SHOULDER,
                NZ_WEEKEND_SHOULDER,
                NZ_OFFPEAK_OVERNIGHT,
            )

            template = get_nz_template(retailer)

            if template:
                tou_periods = template["seasons"]["All Year"]["tou_periods"]
            else:
                tou_periods = {
                    "PEAK": NZ_WEEKDAY_PEAK,
                    "SHOULDER": [*NZ_WEEKDAY_SHOULDER, *NZ_WEEKEND_SHOULDER],
                    "OFF_PEAK": NZ_OFFPEAK_OVERNIGHT,
                }

            retailer_name = NZ_RETAILERS.get(retailer, "Custom NZ Provider")

            # Build energy charges from user input (convert cents to $/kWh)
            energy_charges = {}
            sell_charges = {}
            for period_name in tou_periods:
                if period_name == "PEAK":
                    energy_charges[period_name] = peak_rate / 100
                    sell_charges[period_name] = peak_export / 100
                elif period_name == "SHOULDER":
                    energy_charges[period_name] = shoulder_rate / 100
                    sell_charges[period_name] = (peak_export + offpeak_export) / 200
                elif period_name == "SUPER_OFF_PEAK":
                    energy_charges[period_name] = offpeak_rate / 100
                    sell_charges[period_name] = offpeak_export / 100
                else:
                    energy_charges[period_name] = offpeak_rate / 100
                    sell_charges[period_name] = offpeak_export / 100

            # Build custom tariff and save to automation_store
            custom_tariff = {
                "name": f"{retailer_name} TOU",
                "utility": retailer_name,
                "currency": self._currency(),
                "seasons": {
                    "All Year": {
                        "fromMonth": 1,
                        "toMonth": 12,
                        "tou_periods": tou_periods,
                    }
                },
                "energy_charges": {
                    "All Year": energy_charges,
                },
                "sell_tariff": {
                    "energy_charges": {
                        "All Year": sell_charges,
                    }
                },
            }

            # Save custom tariff to automation_store (same pattern as custom_tariff_options)
            if DOMAIN in self.hass.data:
                for entry_id, entry_data in self.hass.data.get(DOMAIN, {}).items():
                    if (
                        isinstance(entry_data, dict)
                        and "automation_store" in entry_data
                    ):
                        store = entry_data["automation_store"]
                        store.set_custom_tariff(custom_tariff)
                        await store.async_save()

                        # Also update tariff_schedule for immediate use
                        from . import convert_custom_tariff_to_schedule

                        tariff_schedule = convert_custom_tariff_to_schedule(
                            custom_tariff,
                            currency=self._currency(),
                        )
                        entry_data["tariff_schedule"] = tariff_schedule
                        _LOGGER.info(
                            "NZ custom tariff saved via options flow: %s", retailer_name
                        )
                        break

            self._amber_options = user_input
            return await self.async_step_demand_charge_options()

        return self.async_show_form(
            step_id="nz_options",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_NZ_RETAILER,
                        default=self._get_option(CONF_NZ_RETAILER, "octopus_nz"),
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in NZ_RETAILERS.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Required(
                        CONF_NZ_DISTRIBUTION_ZONE,
                        default=self._get_option(CONF_NZ_DISTRIBUTION_ZONE, "vector"),
                    ): SelectSelector(SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=k, label=v)
                            for k, v in NZ_DISTRIBUTION_ZONES.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )),
                    vol.Required(
                        CONF_NZ_PEAK_RATE,
                        default=self._get_option(CONF_NZ_PEAK_RATE, 40.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=200, step=0.1, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_NZ_SHOULDER_RATE,
                        default=self._get_option(CONF_NZ_SHOULDER_RATE, 25.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=200, step=0.1, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_NZ_OFFPEAK_RATE,
                        default=self._get_option(CONF_NZ_OFFPEAK_RATE, 15.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=200, step=0.1, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_NZ_PEAK_EXPORT,
                        default=self._get_option(CONF_NZ_PEAK_EXPORT, 8.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=100, step=0.1, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_NZ_OFFPEAK_EXPORT,
                        default=self._get_option(CONF_NZ_OFFPEAK_EXPORT, 8.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=100, step=0.1, unit_of_measurement=self._selector_unit(),
                        mode=NumberSelectorMode.BOX,
                    )),
                    vol.Required(
                        CONF_NZ_DAILY_SUPPLY,
                        default=self._get_option(CONF_NZ_DAILY_SUPPLY, 200.0),
                    ): NumberSelector(NumberSelectorConfig(
                        min=0, max=1000, step=0.1, unit_of_measurement=self._selector_unit("minor_daily"),
                        mode=NumberSelectorMode.BOX,
                    )),
                }
            ),
        )

    async def async_step_custom_tariff_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure custom tariff — step 1: basic setup (options flow).

        Same multi-step period builder as the initial config flow.
        """
        from .const import DOMAIN

        errors: dict[str, str] = {}
        provider = getattr(self, "_provider", None) or self._get_option(
            CONF_ELECTRICITY_PROVIDER, "other"
        )
        is_agl = provider == "agl"
        is_four4free_custom = (
            getattr(self, "_amber_options", {}).get(CONF_GLOBIRD_PLAN)
            == GLOBIRD_PLAN_FOUR4FREE_CUSTOM
            or self._get_option(CONF_GLOBIRD_PLAN, GLOBIRD_PLAN_NOT_ZEROHERO)
            == GLOBIRD_PLAN_FOUR4FREE_CUSTOM
        )
        rate_step = 0.01 if is_agl else 0.1

        if user_input is not None:
            tariff_type = user_input.get("tariff_type", "tou")
            self._tariff_plan_name = user_input.get("plan_name", "")
            self._tariff_offpeak_rate = user_input.get("offpeak_rate", 15) / 100
            self._tariff_fit_rate = (
                float(
                    getattr(
                        self,
                        "_agl_offpeak_export_rate",
                        self._get_option(
                            CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                            DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                        ),
                    )
                )
                / 100
                if is_agl
                else user_input.get("fit_rate", 5) / 100
            )

            if tariff_type == "flat":
                flat_rate = user_input.get("flat_rate", 30) / 100
                self._tariff_seasons = [
                    {"name": "All Year", "from_month": 1, "to_month": 12}
                ]
                custom_tariff = self._build_tariff_from_periods_compat(
                    [
                        {
                            "name": "ALL",
                            "start": 0,
                            "end": 24,
                            "days": "all_days",
                            "import_rate": flat_rate,
                            "export_rate": self._tariff_fit_rate,
                        }
                    ],
                )
                await self._save_custom_tariff(custom_tariff)
                return await self.async_step_demand_charge_options()

            # TOU — retain existing explicit periods.  Starting from an empty
            # list here meant reopening the editor and saving another period
            # silently replaced the whole tariff with that one period.
            self._tariff_periods = self._custom_tariff_periods(
                getattr(self, "_custom_tariff_for_options", None)
            )
            saved_seasons = self._custom_tariff_seasons(
                getattr(self, "_custom_tariff_for_options", None)
            )
            if user_input.get("seasonal_rates", False):
                self._tariff_seasons = (
                    saved_seasons
                    if saved_seasons
                    and not (
                        len(saved_seasons) == 1
                        and saved_seasons[0]["name"] == "All Year"
                    )
                    else []
                )
                return await self.async_step_tariff_season_options()
            self._tariff_seasons = [
                {"name": "All Year", "from_month": 1, "to_month": 12}
            ]
            for period in self._tariff_periods:
                period["season"] = "All Year"
            return await self.async_step_tariff_period_options()

        # Get current custom tariff defaults
        current_tariff = None
        if DOMAIN in self.hass.data:
            for entry_id, entry_data in self.hass.data.get(DOMAIN, {}).items():
                if isinstance(entry_data, dict) and "automation_store" in entry_data:
                    store = entry_data["automation_store"]
                    current_tariff = store.get_custom_tariff()
                    break
        if is_agl and isinstance(current_tariff, dict):
            current_tariff = current_tariff.get(
                "agl_base_tariff",
                current_tariff,
            )

        default_offpeak = 15
        default_fit = 5
        if current_tariff:
            season_names = list(current_tariff.get("seasons", {}))
            default_season = (
                "All Year" if "All Year" in season_names
                else season_names[0] if season_names else "All Year"
            )
            charges = current_tariff.get("energy_charges", {}).get(
                default_season, {}
            )
            if isinstance(charges, dict) and isinstance(charges.get("rates"), dict):
                charges = charges["rates"]
            # OFF_PEAK_AUTO is the generated uncovered-hours rate when the
            # tariff also contains an explicit OFF_PEAK period.
            offpeak_rate = charges.get("OFF_PEAK_AUTO")
            if not isinstance(offpeak_rate, (int, float)):
                offpeak_rate = charges.get("OFF_PEAK")
            if isinstance(offpeak_rate, (int, float)):
                default_offpeak = round(offpeak_rate * 100, 2)
            sell_charges = (
                current_tariff.get("sell_tariff", {})
                .get("energy_charges", {})
                .get(default_season, {})
            )
            if isinstance(sell_charges, dict) and isinstance(
                sell_charges.get("rates"), dict
            ):
                sell_charges = sell_charges["rates"]
            for k, v in sell_charges.items():
                if k.startswith("OFF_PEAK") or k == "ALL":
                    if isinstance(v, (int, float)):
                        default_fit = round(v * 100, 1)
                        break
        self._custom_tariff_for_options = current_tariff

        tariff_type_options = {
            "flat": "Flat Rate (single rate all day)",
            "tou": "Time of Use (multiple periods)",
        }

        schema_fields: dict[Any, Any] = {
            vol.Optional(
                "plan_name",
                default=(current_tariff or {}).get(
                    "name",
                    (
                        "AGL Battery Rewards"
                        if is_agl
                        else "FOUR4FREE"
                        if is_four4free_custom
                        else ""
                    ),
                ),
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
            vol.Required("tariff_type", default="tou"): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in tariff_type_options.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional("flat_rate", default=30): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=200,
                    step=rate_step,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                "offpeak_rate", default=default_offpeak
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=200,
                    step=rate_step,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                "seasonal_rates",
                default=len((current_tariff or {}).get("seasons", {})) > 1
                or (
                    bool((current_tariff or {}).get("seasons"))
                    and "All Year" not in (current_tariff or {}).get("seasons", {})
                ),
            ): BooleanSelector(),
        }
        if not is_agl:
            schema_fields[
                vol.Required("fit_rate", default=default_fit)
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=-100, max=100, step=0.1,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            )

        return self.async_show_form(
            step_id="custom_tariff_options",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={
                "info": (
                    f"Configure your electricity tariff. All rates in "
                    f"{self._selector_unit()}.\nFor TOU, you'll add time periods "
                    "in the next step."
                    + (
                        " AGL's 17:00-21:00 and off-peak export rates are "
                        "applied automatically."
                        if is_agl
                        else ""
                    )
                ),
            },
        )

    @staticmethod
    def _custom_tariff_seasons(custom_tariff: dict | None) -> list[dict]:
        """Recover ordered season definitions from a saved custom tariff."""
        if not isinstance(custom_tariff, dict):
            return []
        result = []
        for name, season in custom_tariff.get("seasons", {}).items():
            if not isinstance(season, dict):
                continue
            try:
                from_month = int(season.get("fromMonth", 1))
                to_month = int(season.get("toMonth", 12))
            except (TypeError, ValueError):
                continue
            if not PowerSyncConfigFlow._months_in_tariff_season(
                from_month, to_month
            ):
                continue
            result.append(
                {
                    "name": str(name),
                    "from_month": from_month,
                    "to_month": to_month,
                }
            )
        return result

    @staticmethod
    def _custom_tariff_periods(custom_tariff: dict | None) -> list[dict]:
        """Recover explicit TOU periods from a saved custom tariff.

        Newer tariffs retain the user-authored options rows separately because
        the runtime TOU format groups matching rates and expands weekends. For
        legacy tariffs, retain a plain OFF_PEAK unless it exactly matches the
        generated uncovered-hour ranges from the other saved periods.
        """
        if not isinstance(custom_tariff, dict):
            return []

        saved_periods = custom_tariff.get("power_sync_explicit_periods")
        if isinstance(saved_periods, list):
            recovered = []
            for period in saved_periods:
                if not isinstance(period, dict):
                    recovered = []
                    break
                try:
                    name = str(period["name"])
                    start = int(period["start"])
                    end = int(period["end"])
                    days = str(period["days"])
                    import_rate = float(period["import_rate"])
                    export_rate = float(period["export_rate"])
                except (KeyError, TypeError, ValueError):
                    recovered = []
                    break
                if (
                    name not in {"PEAK", "SHOULDER", "OFF_PEAK", "SUPER_OFF_PEAK"}
                    or not 0 <= start <= 24
                    or not 0 <= end <= 24
                    or days not in {"weekdays", "weekends", "all_days"}
                ):
                    recovered = []
                    break
                recovered.append(
                    {
                        "name": name,
                        "start": start,
                        "end": end,
                        "days": days,
                        "import_rate": import_rate,
                        "export_rate": export_rate,
                        **(
                            {"season": str(period["season"])}
                            if "season" in period
                            else {}
                        ),
                    }
                )
            if len(recovered) == len(saved_periods):
                return recovered

        def _legacy_offpeak_is_generated(tou_periods: dict[str, Any]) -> bool:
            """Identify the exact uncovered-hour ranges written by the builder."""
            offpeak = tou_periods.get("OFF_PEAK")
            if not isinstance(offpeak, list):
                return False

            defined_hours_by_day = {day: set() for day in range(7)}
            has_defined_period = False

            def _days_between(start: int, end: int) -> list[int]:
                start %= 7
                end %= 7
                if start <= end:
                    return list(range(start, end + 1))
                return list(range(start, 7)) + list(range(0, end + 1))

            for name, ranges in tou_periods.items():
                if name in {"OFF_PEAK", "OFF_PEAK_AUTO"} or not isinstance(ranges, list):
                    continue
                for item in ranges:
                    if not isinstance(item, dict):
                        return False
                    try:
                        start_hour = int(item["fromHour"])
                        end_hour = int(item["toHour"])
                        days = _days_between(
                            int(item["fromDayOfWeek"]),
                            int(item["toDayOfWeek"]),
                        )
                    except (KeyError, TypeError, ValueError):
                        return False
                    has_defined_period = True
                    for day in days:
                        if start_hour == end_hour:
                            defined_hours_by_day[day].update(range(24))
                        elif start_hour < end_hour:
                            defined_hours_by_day[day].update(range(start_hour, end_hour))
                        else:
                            defined_hours_by_day[day].update(range(start_hour, 24))
                            defined_hours_by_day[(day + 1) % 7].update(range(end_hour))

            gaps: dict[tuple[int, int], list[int]] = {}
            for day, defined_hours in defined_hours_by_day.items():
                gap_start = None
                for hour in range(25):
                    if hour < 24 and hour not in defined_hours:
                        gap_start = hour if gap_start is None else gap_start
                    elif gap_start is not None:
                        gaps.setdefault((gap_start, hour), []).append(day)
                        gap_start = None

            expected = []
            for (start, end), days in gaps.items():
                range_start = previous_day = days[0]
                for day in days[1:] + [None]:
                    if day is not None and day == previous_day + 1:
                        previous_day = day
                        continue
                    expected.append((range_start, previous_day, start, end))
                    if day is not None:
                        range_start = previous_day = day
            if not expected and not has_defined_period:
                expected = [(0, 6, 0, 24)]

            try:
                actual = sorted(
                    (
                        int(item["fromDayOfWeek"]),
                        int(item["toDayOfWeek"]),
                        int(item["fromHour"]),
                        int(item["toHour"]),
                    )
                    for item in offpeak
                    if isinstance(item, dict)
                )
            except (KeyError, TypeError, ValueError):
                return False
            return len(actual) == len(offpeak) and actual == sorted(expected)

        periods: list[dict] = []
        seasons = custom_tariff.get("seasons", {})
        if not isinstance(seasons, dict):
            return periods
        multiple_seasons = len(seasons) > 1 or "All Year" not in seasons
        for season_name, season in seasons.items():
            if not isinstance(season, dict):
                continue
            tou_periods = season.get("tou_periods", {})
            import_rates = custom_tariff.get("energy_charges", {}).get(
                season_name, {}
            )
            export_rates = (
                custom_tariff.get("sell_tariff", {})
                .get("energy_charges", {})
                .get(season_name, {})
            )
            if isinstance(import_rates, dict) and isinstance(
                import_rates.get("rates"), dict
            ):
                import_rates = import_rates["rates"]
            if isinstance(export_rates, dict) and isinstance(
                export_rates.get("rates"), dict
            ):
                export_rates = export_rates["rates"]
            if not isinstance(tou_periods, dict):
                continue

            weekend_ranges: set[tuple[str, int, int, float, float]] = set()
            for internal_name, ranges in tou_periods.items():
                if internal_name == "OFF_PEAK_AUTO":
                    continue
                if (
                    internal_name == "OFF_PEAK"
                    and "OFF_PEAK_AUTO" not in tou_periods
                    and _legacy_offpeak_is_generated(tou_periods)
                ):
                    continue
                if not isinstance(ranges, list):
                    continue
                base_name = internal_name.rsplit("_", 1)[0]
                if base_name not in {
                    "PEAK", "SHOULDER", "OFF_PEAK", "SUPER_OFF_PEAK"
                }:
                    base_name = internal_name
                for item in ranges:
                    if not isinstance(item, dict):
                        continue
                    day_range = (
                        item.get("fromDayOfWeek"), item.get("toDayOfWeek")
                    )
                    days = {
                        (1, 5): "weekdays",
                        (0, 6): "all_days",
                        (0, 0): "weekends",
                        (6, 6): "weekends",
                    }.get(day_range)
                    if days is None:
                        continue
                    import_rate = float(import_rates.get(internal_name, 0))
                    export_rate = float(export_rates.get(internal_name, 0))
                    start = int(item.get("fromHour", 0))
                    end = int(item.get("toHour", 24))
                    weekend_key = (base_name, start, end, import_rate, export_rate)
                    if days == "weekends" and weekend_key in weekend_ranges:
                        continue
                    if days == "weekends":
                        weekend_ranges.add(weekend_key)
                    period = {
                        "name": base_name,
                        "start": start,
                        "end": end,
                        "days": days,
                        "import_rate": import_rate,
                        "export_rate": export_rate,
                    }
                    if multiple_seasons:
                        period["season"] = str(season_name)
                    periods.append(period)
        return periods

    async def async_step_tariff_season_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Edit calendar seasons before editing their TOU periods."""
        errors: dict[str, str] = {}
        seasons = getattr(self, "_tariff_seasons", [])

        if user_input is not None:
            remove_season = user_input.get("remove_season", "none")
            if remove_season != "none":
                self._tariff_seasons = [
                    season
                    for season in seasons
                    if season.get("name") != remove_season
                ]
                self._tariff_periods = [
                    period
                    for period in getattr(self, "_tariff_periods", [])
                    if period.get("season") != remove_season
                ]
                return await self.async_step_tariff_season_options()

            if not user_input.get("finish_seasons", False):
                name = str(user_input.get("season_name", "")).strip()
                try:
                    from_month = int(user_input.get("from_month", 11))
                    to_month = int(user_input.get("to_month", 3))
                except (TypeError, ValueError):
                    from_month = to_month = 0
                existing_names = {
                    str(season.get("name", "")).casefold() for season in seasons
                }
                if not name or name.casefold() in existing_names:
                    errors["base"] = "season_name_invalid"
                elif not PowerSyncConfigFlow._months_in_tariff_season(
                    from_month, to_month
                ):
                    errors["base"] = "season_month_invalid"
                else:
                    seasons.append(
                        {
                            "name": name,
                            "from_month": from_month,
                            "to_month": to_month,
                        }
                    )

            if not errors:
                if user_input.get("add_another", False):
                    return await self.async_step_tariff_season_options()
                error = PowerSyncConfigFlow._tariff_seasons_error(seasons)
                if error:
                    errors["base"] = error
                else:
                    return await self.async_step_tariff_period_options()

        count = len(seasons)
        default_name = "High Season" if count == 0 else "Low Season"
        default_from = "11" if count == 0 else "4"
        default_to = "3" if count == 0 else "10"
        schema_fields: dict[Any, Any] = {
            vol.Optional("season_name", default=default_name): TextSelector(
                TextSelectorConfig(type=TextSelectorType.TEXT)
            ),
            vol.Optional("from_month", default=default_from): SelectSelector(
                SelectSelectorConfig(
                    options=PowerSyncConfigFlow._tariff_month_options(),
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional("to_month", default=default_to): SelectSelector(
                SelectSelectorConfig(
                    options=PowerSyncConfigFlow._tariff_month_options(),
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional("add_another", default=False): BooleanSelector(),
            vol.Optional("finish_seasons", default=False): BooleanSelector(),
        }
        if count:
            schema_fields = {
                vol.Optional("remove_season", default="none"): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value="none", label="Keep all seasons"),
                            *PowerSyncConfigFlow._tariff_season_options(seasons),
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                **schema_fields,
            }

        summary = ", ".join(
            f"{season['name']} ({season['from_month']}-{season['to_month']})"
            for season in seasons
        )
        return self.async_show_form(
            step_id="tariff_season_options",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={"season_info": summary or "No seasons added yet."},
        )

    async def async_step_tariff_period_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Add a tariff time period (options flow). Same as config flow version."""
        from .const import DOMAIN

        errors: dict[str, str] = {}
        provider = getattr(self, "_provider", None) or self._get_option(
            CONF_ELECTRICITY_PROVIDER, "other"
        )
        is_agl = provider == "agl"
        rate_step = 0.01 if is_agl else 0.1

        if user_input is not None:
            remove_period = user_input.get("remove_period", "none")
            if remove_period != "none":
                removed = PowerSyncConfigFlow._pop_tariff_period(
                    self._tariff_periods, remove_period
                )
                if removed is not None:
                    custom_tariff = self._build_tariff_from_periods_compat(
                        self._tariff_periods,
                    )
                    await self._save_custom_tariff(custom_tariff)
                return await self.async_step_tariff_period_options()

            try:
                start_hour = int(user_input.get("period_start", "15:00").split(":")[0])
                end_hour = int(user_input.get("period_end", "21:00").split(":")[0])
            except (ValueError, IndexError):
                start_hour = 15
                end_hour = 21

            period = {
                "name": user_input.get("period_type", "PEAK"),
                "season": user_input.get(
                    "season",
                    getattr(self, "_tariff_seasons", [{"name": "All Year"}])[0][
                        "name"
                    ],
                ),
                "start": start_hour,
                "end": end_hour,
                "days": user_input.get("period_days", "weekdays"),
                "import_rate": user_input.get("import_rate", 45) / 100,
                "export_rate": (
                    float(
                        getattr(
                            self,
                            "_agl_offpeak_export_rate",
                            self._get_option(
                                CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                                DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                            ),
                        )
                    )
                    / 100
                    if is_agl
                    else user_input.get("export_rate", 5) / 100
                ),
            }
            self._tariff_periods.append(period)

            if user_input.get("add_another", False):
                return await self.async_step_tariff_period_options()

            # Done — build and save tariff
            custom_tariff = self._build_tariff_from_periods_compat(
                self._tariff_periods,
            )
            await self._save_custom_tariff(custom_tariff)
            return await self.async_step_demand_charge_options()

        tariff_hour_options = [
            SelectOptionDict(value=f"{h:02d}:00", label=f"{h:02d}:00")
            for h in range(24)
        ]
        day_options = {
            "weekdays": "Weekdays only (Mon-Fri)",
            "weekends": "Weekends only (Sat-Sun)",
            "all_days": "All days (Mon-Sun)",
        }
        period_types = {
            "PEAK": "Peak",
            "SHOULDER": "Shoulder",
            "OFF_PEAK": "Off-Peak",
            "SUPER_OFF_PEAK": "Super Off-Peak",
        }

        count = len(self._tariff_periods)
        added_desc = ""
        if count > 0:
            lines = []
            minor_unit = self._selector_unit()
            rate_precision = 2
            day_labels = {
                "weekdays": "Mon-Fri",
                "weekends": "Sat-Sun",
                "all_days": "Mon-Sun",
            }
            for i, p in enumerate(self._tariff_periods, 1):
                label = {
                    "PEAK": "Peak",
                    "SHOULDER": "Shoulder",
                    "OFF_PEAK": "Off-Peak",
                    "SUPER_OFF_PEAK": "Super Off-Peak",
                }.get(p["name"], p["name"])
                rate_summary = (
                    f"{p['import_rate'] * 100:.{rate_precision}f}"
                    f"{minor_unit} import"
                )
                if not is_agl:
                    rate_summary += (
                        f", {p['export_rate'] * 100:.2f}{minor_unit} export"
                    )
                lines.append(
                    f"{i}. "
                    + (
                        f"{p.get('season')}: "
                        if len(getattr(self, "_tariff_seasons", [])) > 1
                        else ""
                    )
                    + f"{label} {p['start']:02d}:00-{p['end']:02d}:00 "
                    f"{day_labels.get(p.get('days'), 'Mon-Sun')} "
                    f"({rate_summary})"
                )
            added_desc = "Periods added:\n" + "\n".join(lines)

        schema_fields: dict[Any, Any] = {
            vol.Required("period_type", default="PEAK"): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in period_types.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("period_start", default="15:00"): SelectSelector(
                SelectSelectorConfig(
                    options=tariff_hour_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("period_end", default="21:00"): SelectSelector(
                SelectSelectorConfig(
                    options=tariff_hour_options,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional("period_days", default="all_days"): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=k, label=v)
                        for k, v in day_options.items()
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("import_rate", default=45): NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=200,
                    step=rate_step,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Optional("add_another", default=False): BooleanSelector(),
        }
        seasons = getattr(
            self,
            "_tariff_seasons",
            [{"name": "All Year", "from_month": 1, "to_month": 12}],
        )
        if len(seasons) > 1 or seasons[0].get("name") != "All Year":
            schema_fields = {
                vol.Required("season", default=str(seasons[0]["name"])): SelectSelector(
                    SelectSelectorConfig(
                        options=PowerSyncConfigFlow._tariff_season_options(seasons),
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                **schema_fields,
            }
        if count > 0:
            remove_field = vol.Optional("remove_period", default="none")
            schema_fields = {
                remove_field: SelectSelector(
                    SelectSelectorConfig(
                        options=PowerSyncConfigFlow._tariff_period_remove_options(
                            self._tariff_periods
                        ),
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                **schema_fields,
            }
        if not is_agl:
            schema_fields[
                vol.Required("export_rate", default=5)
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=-100, max=200, step=0.1,
                    unit_of_measurement=self._selector_unit(),
                    mode=NumberSelectorMode.BOX,
                )
            )

        return self.async_show_form(
            step_id="tariff_period_options",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
            description_placeholders={
                "period_info": added_desc
                if added_desc
                else "Add your first tariff period. Remaining hours will be off-peak.",
            },
        )

    def _build_tariff_from_periods_compat(self, periods: list[dict]) -> dict:
        """Delegate to ConfigFlow's tariff builder using options flow state."""

        # Create a temporary object with the needed attributes
        class _Ctx:
            pass

        ctx = _Ctx()
        ctx._tariff_offpeak_rate = getattr(self, "_tariff_offpeak_rate", 0.15)
        ctx._tariff_fit_rate = getattr(self, "_tariff_fit_rate", 0.05)
        ctx._tariff_plan_name = getattr(self, "_tariff_plan_name", "")
        ctx._selected_electricity_provider = getattr(
            self,
            "_provider",
            self._get_option(CONF_ELECTRICITY_PROVIDER, "other"),
        )
        ctx._agl_peak_export_rate = getattr(
            self,
            "_agl_peak_export_rate",
            self._get_option(
                CONF_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
                DEFAULT_AGL_BATTERY_REWARDS_PEAK_EXPORT_RATE,
            ),
        )
        ctx._agl_offpeak_export_rate = getattr(
            self,
            "_agl_offpeak_export_rate",
            self._get_option(
                CONF_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
                DEFAULT_AGL_BATTERY_REWARDS_OFFPEAK_EXPORT_RATE,
            ),
        )
        ctx._tariff_currency = self._currency()
        ctx._tariff_seasons = getattr(
            self,
            "_tariff_seasons",
            [{"name": "All Year", "from_month": 1, "to_month": 12}],
        )
        ctx.hass = self.hass
        return PowerSyncConfigFlow._build_tariff_from_periods(ctx, periods)

    async def _save_custom_tariff(self, custom_tariff: dict) -> None:
        """Save custom tariff to automation_store and update live tariff_schedule."""
        from .const import DOMAIN

        if DOMAIN in self.hass.data:
            for entry_id, entry_data in self.hass.data.get(DOMAIN, {}).items():
                if isinstance(entry_data, dict) and "automation_store" in entry_data:
                    store = entry_data["automation_store"]
                    tariff_currency = normalize_currency(
                        custom_tariff.get("currency"),
                        self._currency(),
                    )
                    custom_tariff["currency"] = tariff_currency
                    store.set_custom_tariff(custom_tariff)
                    await store.async_save()

                    from . import convert_custom_tariff_to_schedule

                    tariff_schedule = convert_custom_tariff_to_schedule(
                        custom_tariff,
                        currency=tariff_currency,
                    )
                    entry_data["tariff_schedule"] = tariff_schedule
                    _LOGGER.info("Custom tariff saved via options flow")
                    break
