import os, glob
for p in sorted(glob.glob(os.path.join('data','cache','*.db'))):
    print('%-32s %8.1f MB' % (os.path.basename(p), os.path.getsize(p)/1048576))