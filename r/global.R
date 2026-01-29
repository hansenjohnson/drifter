## global ##
# global vars and fxns for drifter analyses

# libraries ---------------------------------------------------------------

# libraries
library(tuneR)
library(zoo)
library(tidyverse)
library(oce)
library(readxl)
library(patchwork)
library(sf)
library(rnaturalearth)
library(ggspatial)

# mapping -----------------------------------------------------------------

# define focus of map limits (should be consistent with f_site_map)
fmin_lat = 47
fmin_lon = -65.25
fmax_lat = 48.75
fmax_lon = -62.75

load('data/processed/map.rda')

# variables ---------------------------------------------------------------

# fields associated with the $GPRMC NMEA0183 convention
gnrmc_fields = c("message", "utc", "pos_status", "lat","lat_dir","lon","lon_dir","speed_kts","track_true","date","unk1","unk2","unk3")

# functions ---------------------------------------------------------------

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

read_gps = function(idir){
  
  # list files
  flist = list.files(idir, pattern = '*.gps', full.names = T, recursive = T)
  
  # read in GPS data
  OUT = vector("list", length = length(flist))
  for(ii in seq_along(OUT)){
    tmp = read_lines(flist[ii]) 
    OUT[[ii]] = tmp[grepl(pattern = "GNRMC", x = tmp)] %>% 
      as_tibble() %>%
      separate_wider_delim(cols = "value", delim = ',', names = gnrmc_fields, too_few = "align_start") %>%
      mutate(file = basename(flist[ii]))
  }
  
  # flatten and format
  gps = bind_rows(OUT) %>%
    transmute(
      datetime = as.POSIXct(paste0(date,'-',utc), format = "%d%m%y-%H%M%S", tz = 'UTC'),
      lat = ddm2dd_lat(lat),
      lon = ddm2dd_lon(lon),
      speed_kts = as.numeric(speed_kts),
      file)
  
  return(gps)
}

read_log = function(idir){
  
  # list files
  flist = list.files(path = idir, pattern = '.log$', full.names = T, recursive = T)
  
  OUT = vector("list", length(flist))
  for(ii in seq_along(flist)){
    
    # define input file
    ifile = flist[ii]
    
    # skip empty file
    if(file.size(ifile) == 0){
      message('Skipping empty log file in: ', ifile)
      next
      }
    
    # read file
    lg = read_lines(ifile)
    
    # read file details
    filename = basename(ifile)
    fnumber = str_split(string = lg[grepl(x = lg, pattern = "File number")], pattern = ": ", simplify = T)[,2]
    
    # read in parameters
    gps_device = str_split(string = lg[grepl(x = lg, pattern = "GPS_DEVICE")], pattern = "=", simplify = T)[,2]
    audio_device = str_split(string = lg[grepl(x = lg, pattern = "AUDIO_DEVICE")], pattern = "=", simplify = T)[,2]
    sample_rate = str_split(string = lg[grepl(x = lg, pattern = "SAMPLE_RATE")], pattern = "=", simplify = T)[,2]
    adc_gain = str_split(string = lg[grepl(x = lg, pattern = "ADC_GAIN")], pattern = "=", simplify = T)[,2]
    file_duration = str_split(string = lg[grepl(x = lg, pattern = "FILE_DURATION")], pattern = "=", simplify = T)[,2]
    data_directory = str_split(string = lg[grepl(x = lg, pattern = "DATA_DIRECTORY")], pattern = "=", simplify = T)[,2]
    time_limit = str_split(string = lg[grepl(x = lg, pattern = "TIME_LIMIT")], pattern = "=", simplify = T)[,2]
    local_timezone = str_split(string = lg[grepl(x = lg, pattern = "LOCAL_TIMEZONE")], pattern = "=", simplify = T)[,2]
    
    # system voltage
    system_voltage = gsub(x = str_split(string = lg[grepl(x = lg, pattern = "volt=")], pattern = "=", simplify = T)[,2], 
                          pattern = "V", replacement = "") %>% as.numeric()
    
    # clock info
    clock_id = str_split(string = lg[grepl(x = lg, pattern = "Reference ID")], pattern = " : ", simplify = T)[,2]
    ref_timestamp = str_split(string = lg[grepl(x = lg, pattern = "Ref time")], pattern = " : ", simplify = T)[,2]
    ref_time = as.POSIXct(ref_timestamp, format = "%a %b %d %H:%M:%S %Y", tz = 'UTC')
    system_time = str_split(string = lg[grepl(x = lg, pattern = "System time")], pattern = " : ", simplify = T)[,2]
    last_offset = str_split(string = lg[grepl(x = lg, pattern = "Last offset")], pattern = " : ", simplify = T)[,2]
    rms_offset = str_split(string = lg[grepl(x = lg, pattern = "RMS offset")], pattern = " : ", simplify = T)[,2]
    leap_status = str_split(string = lg[grepl(x = lg, pattern = "Leap status")], pattern = " : ", simplify = T)[,2]
    
    # add to table
    OUT[[ii]] = tibble(filename,fnumber,gps_device,audio_device,sample_rate,adc_gain,file_duration,data_directory,
                       time_limit,local_timezone,system_voltage,clock_id,ref_timestamp,ref_time,system_time,
                       last_offset,rms_offset,leap_status)
  }
  
  # collapse
  out = bind_rows(OUT)
  
  return(out)
}

roll_f <- function(x) {
  10*log10(median(10^(x/10)))
}

calc_inband_psd = function(xbit, Fs, Nbit, N = Fs, r = 0.5, lcut, hcut){
  
  # define fixed parameters
  xl <- length(xbit)
  xbit <- xbit/(2^(Nbit-1)) #convert to full scale (+/- 1) via bit depth
  pref <- 1 # set reference pressure (for water) in uPa
  
  # calibration data
  vADC = 2.97  # zero-peak voltage of ADC
  Mh = -164   # hydrophone sensitivity
  G = 48 # system gain 
  S <- Mh + G + 20*log10(1/vADC);		#EQUATION 4
  
  # Divide signal into data segments (corresponds to EQUATION 5)
  N = round(N)						#ensure N is an integer
  nsam = ceiling((xl)-r*N)/((1-r)*N)	#number of segments of length N with overlap r
  xgrid <- matrix(nrow = N,ncol = nsam)	#initialise grid of segmented data for analysis
  for (i in 1:nsam) {					#make grid of segmented data for analysis
    loind <- (i-1)*(1-r)*N+1
    hiind <- (i-1)*(1-r)*N+N
    xgrid[,i] = xbit[loind:hiind]
  }
  
  M <- length(xgrid[1,])
  
  # Define Hann window function (corresponds to EQUATION 6)
  w <- (0.5 - 0.5*cos(2*pi*(1:N)/N))
  alpha <- 0.5 #scaling factor
  
  # apply window function
  xgrid <- xgrid*w/alpha 				
  
  # Compute DFT (corresponds to EQUATION 7)
  X <- abs(mvfft(xgrid))
  
  #Compute power spectrum (EQUATION 8)
  P <- (X/N)^2
  
  #Compute single-side power spectrum (EQUATION 9)
  Pss <- 2*P[0:round(N/2)+1,]
  
  #Compute frequencies of DFT bins
  f <- floor(Fs/2)*seq(1/(N/2),1,len=N/2)
  flow <- which(f >= lcut)[1]			#find index of lcut frequency
  fhigh <- max(which(f <= hcut))		#find index of hcut frequency
  
  # Compute time vector
  tint <- (1-r)*N/Fs
  ttot <- M*tint-tint
  t <- seq(0,ttot,tint)
  
  # sum Pss in define band
  a <- colSums(Pss[flow:fhigh,])
  
  # calculate SPL
  spl <- 10*log10(a/(pref^2))-S    #EQUATION 17  
  
  # convert to PSD (correct for bandwidth)
  delf <- Fs/N; # frequency bin width
  B <- 1.5 # noise power bandwidth; 1.5 for Hann window
  psd <- spl - 10*log10(B*delf)  
  
  # combine output
  d = list(t = t, psd = psd, S = S, tint = tint)
  
  return(d)
}

calc_psd = function(xbit, Fs, Nbit, r = 0.5, N = Fs){
  
  # define fixed parameters
  xl <- length(xbit)
  xbit <- xbit/(2^(Nbit-1)) #convert to full scale (+/- 1) via bit depth
  pref <- 1 # set reference pressure (for water) in uPa
  # N <- Fs # define number of windows
  # r <- 50/100 # window
  lcut=Fs/N
  hcut=Fs/2
  
  # calibration data
  vADC = 2.97  # zero-peak voltage of ADC
  Mh = -164   # hydrophone sensitivity
  G = 48 # system gain 
  S <- Mh + G + 20*log10(1/vADC);		#EQUATION 4
  
  # Divide signal into data segments (corresponds to EQUATION 5)
  N = round(N)						#ensure N is an integer
  nsam = ceiling((xl)-r*N)/((1-r)*N)	#number of segments of length N with overlap r
  xgrid <- matrix(nrow = N,ncol = nsam)	#initialise grid of segmented data for analysis
  for (i in 1:nsam) {					#make grid of segmented data for analysis
    loind <- (i-1)*(1-r)*N+1
    hiind <- (i-1)*(1-r)*N+N
    xgrid[,i] = xbit[loind:hiind]
  }
  
  M <- length(xgrid[1,])
  
  # Define Hann window function (corresponds to EQUATION 6)
  w <- (0.5 - 0.5*cos(2*pi*(1:N)/N))
  alpha <- 0.5 #scaling factor
  
  # apply window function
  xgrid <- xgrid*w/alpha 				
  
  # Compute DFT (corresponds to EQUATION 7)
  X <- abs(mvfft(xgrid))
  
  #Compute power spectrum (EQUATION 8)
  P <- (X/N)^2
  
  #Compute single-side power spectrum (EQUATION 9)
  Pss <- 2*P[0:round(N/2)+1,]
  
  #Compute frequencies of DFT bins
  f <- floor(Fs/2)*seq(1/(N/2),1,len=N/2)
  flow <- which(f >= lcut)[1]			#find index of lcut frequency
  fhigh <- max(which(f <= hcut))		#find index of hcut frequency
  f <- f[flow:fhigh]					#limit frequencies to user-defined range
  nf <- length(f)						#number of frequency bins
  
  #Compute PSD in 
  B <- (1/N)*(sum((w/alpha)^2))		#noise power bandwidth (EQUATION 12)
  delf <- Fs/N;						#frequency bin width
  a_psd <- 10*log10((1/(delf*B))*Pss[flow:fhigh,]/(pref^2))-S  #PSD (EQUATION 11)
  
  # Compute time vector
  tint <- (1-r)*N/Fs
  ttot <- M*tint-tint
  t <- seq(0,ttot,tint)
  
  # assemble output data
  out = list(
    t = t,
    f = f,
    a = t(a_psd)
  )
  
  return(out)
}

# process -----------------------------------------------------------------

read_wavs = function(idir, plot_spec = FALSE){
  
  fname = list.files(pattern = '*.wav', path = idir, recursive = T, full.names = F)
  flist = list.files(pattern = '*.wav', path = idir, recursive = T, full.names = T)
  
  # loop through all audio files
  OUT = vector('list', length(flist))
  for(ii in seq_along(flist)){
    
    # input file
    ifile = flist[ii]
    
    # skip empty file
    if(file.size(ifile) == 0){
      message('Skipping empty wav file in: ', ifile)
      next
    }
    
    # read audio and extract data
    wv = readWave(filename = ifile)
    Nbit = wv@bit
    Fs = wv@samp.rate
    x = wv@left
    n = length(x)
    dur = n/Fs
    fmin = 50 # Hz
    fmax = 2000 # Hz
    snp = 3 # snippet duration (s)
    
    # calculate PSD
    PSD = calc_inband_psd(xbit = x, Fs = Fs, Nbit = Nbit, lcut = fmin, hcut = fmax)
    
    # extract data
    t <- PSD$t
    a <- PSD$psd
    S <- PSD$S
    tint <- PSD$tint
    
    # compute rolling average
    am <- rollapply(a, width = snp, FUN = roll_f, fill = NA, align = 'center')
    
    # extract NL
    nl_i <- which.min(am)
    nl <- am[nl_i]
    nl_t0 <- t[nl_i]-snp/2
    nl_t1 <- nl_t0+snp
    
    # add to output table
    OUT[[ii]] = 
      tibble(filepath = fname[ii], nbit=Nbit, sample_rate=Fs, n_samples=n, 
             duration=dur, fmin = fmin, fmax = fmax, noise_level = nl)
    
    # plot
    if(plot_spec){
      
      # define output file
      ffile = paste0(pdir, ii, '.jpg')
      
      # write to figure file
      jpeg(filename = ffile, width = 8, height = 5, units = 'in', res = 300)
      
      # compute psd
      psd <- calc_psd(xbit = x, r = 0.95, N = 4096, Fs = Fs, Nbit = Nbit)
      
      # plot
      mr = c(3, 4, 1, 4)
      par(mar = mr)
      imagep(psd$t,psd$f,psd$a,yaxt="n", ylim = c(fmin,fmax), mar = mr,
             col = oce.colorsViridis(512), xlab="Time (s)",ylab="Frequency (Hz)",xaxt="n", 
             drawPalette=FALSE, decimate=TRUE)
      rect(xleft = nl_t0, xright = nl_t1, ybottom = fmin, ytop = fmax, border = 'red', lwd = 2)
      mtext(text = paste0('Filepath: ', ifile), 
            side = 3, line = -1, adj = 0)
      mtext(text = paste0('Noise level: ', round(nl, 1), ' dB'), 
            side = 3, line = -2, adj = 0)
      mtext(text = paste0('fmin: ', round(fmin, 1), ' Hz     fmax: ', round(fmax, 1), ' Hz     dur: ', round(snp,1), ' s'), 
            side = 3, line = -3, adj = 0)
      
      par(new=TRUE)
      par(xaxs="i")
      plot(x = t, y = am, type = "l", xaxt = "n", yaxt = "n", ylab = "", xlab = "",xlim = c(0,dur))
      axis(side = 4)
      mtext(expression("PSD (dB re 1 "*mu*"Pa"^2*" Hz"^-1*")"), side = 4, line = 2)
      
      dev.off()
    }
  }
  # collapse
  out = bind_rows(OUT)
  
  # return
  return(out)
}
