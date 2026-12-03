include("$(PORT_DIR)/boards/manifest.py")

# Frozen boot script
module("_boot.py")

# Utils
require("time")

# Bluetooth
require("aioble")

# Register external library
add_library("micropython-steami-lib", "$(STEAMI_LIB_DIR)")

require("mcp23009e", library="micropython-steami-lib")
require("ssd1327", library="micropython-steami-lib")
require("gc9a01", library="micropython-steami-lib")
require("apds9960", library="micropython-steami-lib")
require("bq27441", library="micropython-steami-lib")
require("vl53l1x", library="micropython-steami-lib")
require("lis2mdl", library="micropython-steami-lib")
require("wsen-hids", library="micropython-steami-lib")
require("wsen-pads", library="micropython-steami-lib")
require("ism330dl", library="micropython-steami-lib")
require("daplink_bridge", library="micropython-steami-lib")
require("daplink_flash", library="micropython-steami-lib")
require("steami_config", library="micropython-steami-lib")
require("bme280", library="micropython-steami-lib")
require("steami_screen", library="micropython-steami-lib")
require("im34dt05", library="micropython-steami-lib")
require("steami", library="micropython-steami-lib")
