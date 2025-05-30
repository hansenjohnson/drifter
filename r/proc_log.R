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

df = tibble(fname = rep(NA, length(flist)), voltage = rep(NA, length(flist)))
for(ii in seq_along(flist)){
  ifile = flist[ii]
  
  # read file
  lg = read_lines(ifile)
  
  # extract file name
  df$fname[ii] = gsub(pattern = ".log", replacement = "", x = basename(ifile))
  
  # extract voltage
  tmp = gsub(pattern = "volt=", replacement = "", lg[15])
  df$voltage[ii] = gsub(pattern = "V", replacement = "", tmp) %>% as.numeric()
  
}

df$number = seq(1,nrow(df),1)

ggplot(df, aes(x = number, y = voltage))+
  geom_path()+
  geom_point()
