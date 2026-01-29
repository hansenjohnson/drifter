## proc_gps ##
# process gps data in nmea0183 format from rpi drifter

# input -------------------------------------------------------------------

# GPS file directory
idir = '/Volumes/Navy Drone/Drifter 2025/GSL/2025-07-05-CWI-NEA/'

# plot map?
plot_map = TRUE

# create csv of gps data?
make_csv = FALSE

# setup -------------------------------------------------------------------

# libraries
library(tidyverse)
library(leaflet)

# fields associated with the $GPRMC NMEA0183 convention
gnrmc_fields = c("message", "utc", "pos_status", "lat","lat_dir","lon","lon_dir","speed_kts","track_true","date","unk1","unk2","unk3")

# functions
ddm2dd_lat = function(tmp){
  lat_deg = substr(tmp, start = 0, 2) %>% as.numeric()
  lat_min = substr(tmp, start = 3, 9) %>% as.numeric()
  lat_dd = lat_deg+lat_min/60
  return(lat_dd)
}

ddm2dd_lon = function(tmp){
  lon_deg = substr(tmp, start = 0, 3) %>% as.numeric()
  lon_min = substr(tmp, start = 4, 10) %>% as.numeric()
  lon_dd = -lon_deg-lon_min/60
  return(lon_dd)
}

# output file
ofile = paste0(idir,'processed_gps.csv')

# process -----------------------------------------------------------------

# list files
flist = list.files(idir, pattern = '*.gps', full.names = T, recursive = T)

# read in GPS data
OUT = vector("list", length = length(flist))
for(ii in seq_along(OUT)){
  tmp = read_lines(flist[ii]) 
  OUT[[ii]] = tmp[grepl(pattern = "GNRMC", x = tmp)] %>% 
    as_tibble() %>%
    separate_wider_delim(cols = "value", delim = ',', names = gnrmc_fields, too_few = "debug")
}

# flatten and format
gps = bind_rows(OUT) %>%
  transmute(
    datetime = as.POSIXct(paste0(date,'-',utc), format = "%d%m%y-%H%M%S", tz = 'UTC'),
    lat = ddm2dd_lat(lat),
    lon = ddm2dd_lon(lon),
    speed_kts = as.numeric(speed_kts))

# write csv
if(make_csv){
  write_csv(gps, file = ofile)
}


# plot quick map
if(plot_map){
  library(leaflet)
  leaflet() %>%
    addTiles() %>%
    addPolylines(data = gps, lng=~lon, lat=~lat,
                 color = 'black')
}
