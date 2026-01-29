## proc_map_data ##
# Read and save bathymetry and coastline data for later use

# input -------------------------------------------------------------------

# map file
map_file = 'data/processed/map.rda'

# download map data from here, then extract the zipped file
# 'https://www.ngdc.noaa.gov/mgg/shorelines/data/gshhg/latest/gshhg-bin-2.3.7.zip'

# path to coastline data
gshhs_path = '/Users/hjohnson/Data/coastline/gshhg-bin-2.3.7/gshhs_f.b'

# path to bathy data
gebco_path = 'data/raw/GEBCO/gebco_2022_n51.0_s39.0_w-72.0_e-58.0.nc'

# set lat/lon limits
min_lat = 39
min_lon = -72
max_lat = 51
max_lon = -58

# bathymetry resolution (arc minutes)
res = 1

# process -----------------------------------------------------------------

if (!file.exists(map_file)) {
  # libraries
  library(marmap)
  library(tidyverse)
  library(sf)
  
  # download etopo1 bathymetry data
  # b = getNOAA.bathy(min_lon, max_lon, min_lat, max_lat, res)
  b = readGEBCO.bathy(gebco_path, resolution = res)
  
  # convert bathymetry to data frame
  bf = fortify.bathy(b)
  
  # fix bathy data
  bf = bf %>% dplyr::filter(x >= min_lon & x <= max_lon & y >= min_lat & y <= max_lat)
  bf$z[bf$z>=0]=0
  bf$z = abs(bf$z)
  
  # read in coastline data for specific region and convert to sf format
  # cf = getRgshhsMap(gshhs_path,
  #                   xlim = c(min_lon, max_lon),
  #                   ylim = c(min_lat, max_lat)) %>%
  #   st_as_sf()
  # map_lims = c(xmin=min_lon, xmax=max_lon, ymin=min_lat, ymax=max_lat)
  
  # alternative for new R version (deprecated maptools package)
  # sf_use_s2(FALSE)
  bbox = c(xmin=min_lon, xmax=max_lon, ymin=min_lat, ymax=max_lat)
  shp = read_sf('/Users/hjohnson/Data/coastline/gshhg-shp-2.3.7/GSHHS_shp/f/GSHHS_f_L1.shp')
  bbox = st_as_sfc(st_bbox(bbox,crs = st_crs(shp)))
  # tmp = cf %>% sf::st_buffer(dist = 0) %>% st_crop(bbox)
  cf = shp %>% st_make_valid() %>% st_crop(bbox)
  
  # save all data
  save(b, cf, bf, min_lon, max_lon, min_lat, max_lat, file = map_file)
  
  message('Map data saved at: ', map_file)
} else {
  message('Map data exists at: ', map_file)
}