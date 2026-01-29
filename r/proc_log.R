## proc_log ##
# process log data from rpi drifter

# input -------------------------------------------------------------------

# log file directory
idir = 'tests/16-overnight/data/dep_01/'

# setup -------------------------------------------------------------------

# libraries
library(tidyverse)
library(leaflet)

# process -----------------------------------------------------------------

# list files
flist = list.files(path = idir, pattern = '.log$', full.names = T, recursive = T)

OUT = vector("list", length(flist))
for(ii in seq_along(flist)){
  
  # define input file
  ifile = flist[ii]
  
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

