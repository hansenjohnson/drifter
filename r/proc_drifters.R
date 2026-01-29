## proc_drifters ##
# summarize drifter deployments

# input -------------------------------------------------------------------

# deployment directory
depdir = '/Volumes/Drone1/Drifter Data GSL 2025/'

# overwrite?
overwrite = FALSE

# figure location
fdir = 'figures/deployments/'

# interim data location
odir = 'data/interim/'

# summary data
pfile = 'data/processed/2025_gsl_summary.rds'
efile = 'data/processed/2025_gsl_summary.csv'
ofile = 'data/processed/2025_gsl_data.rds'

# setup -------------------------------------------------------------------

source("r/global.R")
if(!dir.exists(odir)){dir.create(odir,recursive = T)}
if(!dir.exists(fdir)){dir.create(fdir,recursive = T)}

# process -----------------------------------------------------------------

# list all deployments
alldirs = list.dirs(depdir, full.names = T, recursive = T)
dirlist = alldirs[grepl(pattern = "dep_", alldirs)]

# loop through all
D = PARAMS = vector('list',length(dirlist))
for(ii in seq_along(dirlist)){
  idir = normalizePath(dirlist[ii])
  
  # start message
  message('Processing drifter deployment in: ', idir)
  
  # extract folder parts
  prts = str_split(string = idir, pattern = "/", simplify = T)
  day_name = prts[ncol(prts)-1]
  dep_name = prts[ncol(prts)]
  
  # define deployment id
  dep_id = paste0(day_name, '_', dep_name)
  
  # define data file
  dfile = paste0(odir, '/', dep_id, '.rda')
  
  if(!file.exists(dfile)|overwrite){
    
    # list dep files
    flog = list.files(path = idir, pattern = '*.log$')
    fwav = list.files(path = idir, pattern = '*.wav$')
    fgps = list.files(path = idir, pattern = '*.gps$')
    dlog = list.files(path = idir, pattern = 'log.txt')
    
    # skip short deployments
    if(length(fwav)<3){
      message("Skipping short deployment")
      next
    }
    
    # search for missing files
    flogb = gsub(pattern = ".log", replacement = "", x = flog)
    fwavb = gsub(pattern = ".wav", replacement = "", x = fwav)
    fgpsb = gsub(pattern = ".gps", replacement = "", x = fgps)
    
    # wav files with no associated log file
    wav_i = flogb %in% fwavb
    if(FALSE %in% wav_i){
      missing_wav = paste0(flogb[!wav_i],'.wav')
      message("Missing audio files: ", paste(missing_wav,collapse = " "))
    }
    # gps files with no associated log file
    gps_i = flogb %in% fgpsb
    if(FALSE %in% gps_i){
      missing_gps = paste0(flogb[!gps_i],'.gps')
      message("Missing gps files: ", paste(missing_gps,collapse = " "))
    }
    # log files with no associated gps file
    log_i = fgpsb %in% flogb
    if(FALSE %in% gps_i){
      missing_log = paste0(fgpsb[!log_i],'.log')
      message("Missing log files: ", paste(missing_log,collapse = " "))
    }
    
    # read in gps data
    gpss = read_gps(idir)
    
    # read in log data
    logs = read_log(idir)
    
    # read in wav data
    wavs = read_wavs(idir)
    
    # fix first file start time
    logs$corr_time = logs$ref_time
    if(logs$leap_status[1] != "Normal" & logs$leap_status[2] == "Normal"){
      logs$corr_time[1] = logs$ref_time[2] - as.numeric(logs$file_duration[1])
      message("Start time of first file corrected")
    }
    
    ## extract dep params ##
    
    # start time
    stime = min(logs$corr_time)
    # recording duration (s)
    rtime = sum(wavs$duration)
    rtime_h = round(rtime/60/60, 2)
    # end time
    etime = round(stime+rtime)
    # start location
    start = gpss %>% drop_na() %>% slice(1)
    slon = round(start$lon,4)
    slat = round(start$lat,4)
    # end location
    end = gpss %>% drop_na() %>% slice_tail(n=1)
    elon = round(end$lon,4)
    elat = round(end$lat,4)
    # distance covered
    path = geodDist(longitude1 = gpss$lon, latitude1 = gpss$lat, alongPath = TRUE)
    dist = round(max(path, na.rm = T),2)
    # average speed
    avg_spd = round(mean(gpss$speed_kts, na.rm = T),2)
    # average noise level
    avg_noise = round(mean(wavs$noise_level, na.rm = T),2)
    
    # combine
    params = tibble(dep_id,stime,rtime,rtime_h,etime,slon,slat,elon,elat,dist,avg_spd,avg_noise)
    
    # add local coordinates
    gpss_na = gpss %>% drop_na()
    xy = geodXy(longitude = gpss$lon, latitude = gpss$lat, longitudeRef = gpss_na$lon[1], latitudeRef = gpss_na$lat[1])/1e3
    gpss = cbind(gpss,xy)
    
    # compute elapsed time
    wavs$elapsed_time = cumsum(wavs$duration)
    wavs$elapsed_min = wavs$elapsed_time/60
    
    # merge audio and log data
    wavs$id = gsub(pattern = ".wav", replacement = "", x = wavs$filepath)
    logs$id = gsub(pattern = ".log", replacement = "", x = logs$filename)
    df = full_join(wavs,logs,by="id")
    
    # add gps data
    gpss$id = gsub(pattern = ".gps", replacement = "", x = gpss$file)
    d = full_join(gpss,df,by='id')
    
    # add deployment id
    d$dep_id = dep_id
    
    # save 
    save(d, params, file = dfile)
    
    ## plots ##
    txt = paste(
      paste0("Day folder: ", day_name),
      paste0("Deployment: ", dep_name),
      paste0("Start time: ", stime, " UTC"),
      paste0("Run time: ", rtime_h, " h"),
      paste0("End time: ", etime, " UTC"),
      paste0("Start location: ", slat, ", ", slon),
      paste0("End location: ", elat, ", ", elon),
      paste0("Distance: ", dist, " km"),
      paste0("Average speed: ", avg_spd, " kts"),
      paste0("Average noise: ", avg_noise, " dB re 1uPa"),
      sep = '\n'
    )
    
    p0 = ggplot()+
      annotate("text", x = 0, y = 3, label = txt, hjust = 0, vjust = 1)+
      lims(x = c(0,1), y = c(0,3))+
      labs(subtitle = dep_id)+
      theme_void()
    
    # plot: drift track
    lim_n = max(abs(c(gpss$x,gpss$y)), na.rm = T)
    lims = c(-lim_n,lim_n)
    p1 = ggplot()+
      geom_path(data = gpss, aes(x = x, y = y))+
      coord_equal(xlim = lims, ylim = lims)+
      labs(x = 'Easting (km)', y = 'Northing (km)')+
      theme_bw()
    
    # plot: background noise level
    p2 = ggplot()+
      geom_path(data = df, aes(x = elapsed_min, y = noise_level))+
      labs(x = 'Elapsed time (min)', y = 'Noise level (dB re 1 uPa)')+
      theme_bw()
    
    # plot: map
    p3 = ggplot()+
      
      # bathymetry
      geom_contour_filled(data=bf, aes(x=x,y=y,z=z), color = NA,
                          breaks = c(seq(from = 0,to = 150, by = 25), 250, 550))+
      # scale_fill_grey(start = 0.9, end = 0.3)+
      scale_fill_brewer(palette = 'Blues') +
      
      # coastline
      geom_sf(data = cf,fill = "cornsilk",color = "cornsilk4", size = 0.1)+
      
      # path
      geom_path(data = gpss, aes(x = lon, y = lat))+
      geom_point(aes(x = slon, y = slat), size = 3, shape = 1, color = 'red')+
      geom_point(aes(x = elon, y = elat), size = 3, shape = 1, color = 'black')+
      
      # scale
      annotation_scale(location = 'bl') +
      
      # formatting
      coord_sf(xlim = c(fmin_lon, fmax_lon), ylim = c(fmin_lat, fmax_lat), expand = FALSE)+
      labs(x = NULL, y = NULL, fill = NULL, color = NULL)+
      theme_void()+
      theme(strip.text = element_text(size = 14),text = element_text(size = 14))+
      guides(fill = FALSE)
    
    # plot
    p = wrap_plots(p0,p3,p1,p2, ncol = 2)
    
    # save
    ggsave(filename = paste0(dep_id,'.png'), plot = p, path = fdir, 
           width = 8, height = 8, units = "in", dpi = 300)
    
  } else {
    
    message("Loading saved data file here: ", dfile)
    load(dfile)
    
  }
  
  # store data
  D[[ii]] = d
  PARAMS[[ii]] = params
  message("Done :)")
  message("")
}

# collapse
d = bind_rows(D)
params = bind_rows(PARAMS)

# totals
total_deps = nrow(params)
total_h = sum(params$rtime_h, na.rm = T)
total_dist = sum(params$dist)

message('Total of ', total_deps, ' deployments, ', total_h, ' hours, and ', total_dist, ' km drifted')

# save
saveRDS(object = d, file = ofile)
message("All data saved as: ", ofile)
saveRDS(object = params, file = pfile)
write_csv(x = params, file = efile)
message("All summary data saved as: ", pfile, " and ", efile)

