from datapipe import DataPipe
import pandas as pd
import time
from datetime import datetime
import psycopg2
from psycopg2 import sql, OperationalError, Error

# # Database connection parameters
# DB_CONFIG = {
#     "dbname": "solarmon",
#     "user": "stephen",
#     "password": "",
#     "host": "localhost",  # or your DB server IP
#     "port": 5432
# }

# def create_connection():
#     """Establish a connection to the PostgreSQL database."""
#     try:
#         conn = psycopg2.connect(**DB_CONFIG)
#         print("✅ Connection successful")
#         return conn
#     except OperationalError as e:
#         print(f"❌ Connection failed: {e}")
#         return None

# create_connection()


dataPipe = DataPipe()
dataStream = dataPipe.read()


for dicts in dataStream:
    invData = dicts[0]
    ccData = dicts[1]
    battMonData = dicts[2]
    # if int(battMonData['extraDataId']) > 64:
    #     battMonData['extraDataId'] = int(battMonData['extraDataId']) - 64
    #     battMonData['extraData'] = int(battMonData['extraData']) *-1
    # if battMonData['extraDataId'] == '07':
    #     print("Today's Minimum SOC: %s" % battMonData['extraData'])
    # for key, value in ccData.items():
    #     print(key, value)
    print(battMonData['extraDataId'])
    print(battMonData['extraData'])
    print(ccData['dailyKWh'])

# # #         now = datetime.now()
