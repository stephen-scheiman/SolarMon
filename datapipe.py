import socket
from datetime import datetime
import psycopg2
from psycopg2 import sql, OperationalError, Error

# Database connection parameters
DB_CONFIG = {
    "dbname": "solarmon",
    "user": "stephen",
    "password": "",
    "host": "localhost",  # or your DB server IP
    "port": 5432
}

def create_connection():
    """Establish a connection to the PostgreSQL database."""
    try:
        conn = psycopg2.connect(**DB_CONFIG)
        print("✅ Connection successful")
        return conn
    except OperationalError as e:
        print(f"❌ Connection failed: {e}")
        return None



invDict = {}
ccDict = {}
battMonDict = {}


class DataPipe:
    def __init__(self):
        self.UDP_IP = '0.0.0.0'
        self.UDP_PORT = 57027
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.xtraData = {
          8:"Today's net input AH",
          9:"Today's net output AH",
          10:"Today's net input kWH",
          11:"Today's net output kWH"
        }

    def log(self, *args):
        with open('solar_log.txt', 'a') as file: 
                file.write(str(args) + '\n')

    def write2db(self, *args):
        conn = create_connection()
        if conn is None:
            print("❌ Cannot write to database: No connection.")
            return
        cursor = conn.cursor()
        insert_query = "INSERT INTO details (%s) VALUES %s"
        cursor.execute(insert_query, (AsIs(','.join(invDict.keys())), tuple(invDict.values())))
 


    def read(self):
        # 2. Bind the socket to the IP and port
        self.sock.bind((self.UDP_IP, self.UDP_PORT))

        print(f'Listening for UDP packets on port {self.UDP_PORT}...')

        # 3. Continuously listen for incoming packets
        try:
            while True:
            # Buffer size is 1024 bytes. recvfrom blocks until data arrives.
                data, addr = self.sock.recvfrom(1024)
                
                # Decode bytes back to a string
                message = data.decode('utf-8')
                
                # print(f"Received message from {addr}: {message}")

                self.parse(message)

                self.log(invDict, ccDict, battMonDict)

                # self.write2db(invDict)

                yield invDict, ccDict, battMonDict

        except KeyboardInterrupt:
            print('\nStopping UDP receiver...')
        finally:
            self.sock.close()




    def parse(self, message):
        if 'obpre' not in message and 'Open' not in message:
            tagRemoved = message.replace('[0090EA-E0FC3F]', '')
            dataList = str.split(tagRemoved, '<')

            dataStream01 = dataList[1].replace('>', '')
            dataStream03 = dataList[2].replace('>', '')
            dataStream04 = dataList[3].replace('>', '')

            currentTime = datetime.now().strftime("%Y-%m-%d,%H:%M:%S")

            inverterData = currentTime + ',' + dataStream01
            ccData = currentTime + ',' + dataStream03
            battMonData = currentTime + ',' + dataStream04

            invList = str.split(inverterData, ',')
            ccList = str.split(ccData, ',')
            battMonList = str.split(battMonData, ',')

            self.log(invList)
            self.log(ccList)
            self.log(battMonList)

            global invDict
            global ccDict
            global battMonDict

            invDict = {
                'devPort':int(invList[2]),
                'L1InvCurr':int(invList[4]),
                'L1ChrgCurr':int(invList[5]),
                'L1GenInputV':int(invList[9]),
                'L1OutV':int(invList[10]),
                'L2InvCurr':int(invList[11]),
                'L2ChrgCurr':int(invList[12]),
                'L2GenInputV':int(invList[16]),
                'L2OutV':int(invList[17]),
                'InvOpMode':int(invList[18]),
                'InvErrCode':int(invList[19]),
                'InvACMode':int(invList[20]),
                'InvBattV':int(invList[21]),
            }

            ccDict = {
                'devPort':int(ccList[2]),
                'ccCurr':int(ccList[5]),
                'pvCurr':int(ccList[6]),
                'pvVolt':int(ccList[7]),
                'dailyKWh':int(ccList[8]),
                'ccAmps':int(ccList[9]),
                'ccMode':int(ccList[12]),
                'ccBattVolt':int(ccList[13]),
                'dailyAh':int(ccList[14])
            }

            battMonDict = {
                'devPort':int(battMonList[2]),
                'extraDataId':int(battMonList[7]),
                'extraData':int(battMonList[8]),
            }

        


    

   




