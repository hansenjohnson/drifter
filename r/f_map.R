## f_map ##
# deployment map

# setup -------------------------------------------------------------------

source("r/global.R")

# process -----------------------------------------------------------------

# read in data
d = readRDS('data/processed/2025_gsl_data.rds') %>%
  drop_na(lat, lon)
s = readRDS('data/processed/2025_gsl_summary.rds')

# plot: map
p = ggplot()+
  
  # bathymetry
  geom_contour_filled(data=bf, aes(x=x,y=y,z=z), color = NA,
                      breaks = c(seq(from = 0,to = 150, by = 25), 250, 550))+
  # scale_fill_grey(start = 0.9, end = 0.3)+
  scale_fill_brewer(palette = 'Blues') +

  # coastline
  geom_sf(data = cf,fill = "cornsilk",color = "cornsilk4", size = 0.1)+
  
  # path
  geom_point(data = s, aes(x = slon, y = slat), size = 3, shape = 21, fill = 'red')+
  geom_path(data = d, aes(x = lon, y = lat, group = dep_id))+
  # geom_point(data = s, aes(x = slon, y = slat), size = 3, shape = 1, color = 'red')+
  
  # labels
  geom_text(aes(x = -64.35, y = 47.35, label = 'Shediac Valley', angle = 60))+
  geom_text(aes(x = -64.6, y = 48.15, label = 'Chaleur Bay', angle = 35))+
  geom_text(aes(x = -64.7, y = 48.55, label = 'Québec', angle = 0))+
  geom_text(aes(x = -65.2, y = 47.5, label = 'New\nBrunswick', angle = 0, hjust = 0, vjust = 1))+
  geom_text(aes(x = -64.706, y = 47.746, label = 'Shippagan', angle = 0, hjust = 1, vjust = 1))+
  geom_point(aes(x = -64.706, y = 47.746))+
  
  # scale
  annotation_scale(location = 'bl') +
  
  # formatting
  coord_sf(xlim = c(fmin_lon, fmax_lon), ylim = c(fmin_lat, fmax_lat), expand = FALSE)+
  labs(x = NULL, y = NULL, fill = NULL, color = NULL)+
  theme_void()+
  theme(strip.text = element_text(size = 14),text = element_text(size = 14))+
  guides(fill = FALSE)

# save
ggsave(filename = 'gsl_summary_map.png', plot = p, path = 'figures',
       width = 5, height = 5, units = "in", dpi = 300)

