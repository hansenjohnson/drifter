## proc_wav ##
# process wav data from rpi drifter

# input -------------------------------------------------------------------

# input directory
idir = '/Volumes/Navy Drone/Drifter 2025/GSL/2025-06-19-CWI-NEA/dep_01/'

# plot spectrogram
plot_spec = F

# setup -------------------------------------------------------------------

# libraries
library(tuneR)
library(zoo)
library(tidyverse)
library(oce)
library(readxl)


# functions ---------------------------------------------------------------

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

fname = list.files(pattern = '*.wav', path = idir, recursive = T, full.names = F)
flist = list.files(pattern = '*.wav', path = idir, recursive = T, full.names = T)

# loop through all audio files
OUT = vector('list', length(flist))
for(ii in seq_along(flist)){
  
  # input file
  ifile = flist[ii]
  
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
