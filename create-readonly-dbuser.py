readoly-dbuser.py
#################
import sys
import json
import boto3
import random
import string
import mysql.connector

PROJECT = sys.argv[1]
ENVIRONMENT = sys.argv[2]
REGION = sys.argv[3]
DB_PORT = sys.argv[4]

#Check if the environment is entered correct and provided
if not ENVIRONMENT:
    print(f"Environment name must be provided.")
    exit(1)
elif ENVIRONMENT not in ["dev", "qa", "sbx"] or ENVIRONMENT in ["prod", "stage"]:
    print(f"The script is not intended to run in the '{ENVIRONMENT}' environment.")
    print(f"Please check if the provided Environment name is correct.")
    exit()
else:
    try:
        #Set AWS account ids for environments
        env_to_account_mapping = {
            "dev": "<AWS_ACCOUNT_ID>", 
            "qa": "<AWS_ACCOUNT_ID>", 
            "sbx": "<AWS_ACCOUNT_ID>", 
        }
        ROLE_ARN = f"arn:aws:iam::{env_to_account_mapping[ENVIRONMENT]}:role/<project>-{ENVIRONMENT}-tf-role"
        role_session_name = "AssumedRoleSession"
        print(f"Assuming the role for environment '{ENVIRONMENT}'")

        sts_client = boto3.client('sts')
        response = sts_client.assume_role(RoleArn=ROLE_ARN, RoleSessionName=role_session_name)
        
        session = boto3.Session(aws_access_key_id=response['Credentials']['AccessKeyId'],
                            aws_secret_access_key=response['Credentials']['SecretAccessKey'],
                            aws_session_token=response['Credentials']['SessionToken'])
        
        if 'Credentials' in response:
            #Retrieve Database Cluster Secret dynamically based on prefix
            SECRET_NAME_PREFIX = "rds!cluster-"  
            #Secret name to be created
            SECRET_NAME = f"{PROJECT}-{ENVIRONMENT}-readonly-db-user-{REGION}"
            #Read-only username and password to be created or updated for for readonly user
            READONLY_USER = "readonly-user"
            READONLY_PASSWORD = ''.join(random.choices(string.ascii_letters + string.digits, k=16))
            #Custom key names for readonly username and password
            USERNAME_KEY = f"{PROJECT}-{ENVIRONMENT}-readonly-db-username"
            PASSWORD_KEY = f"{PROJECT}-{ENVIRONMENT}-readonly-db-password"
            #Cluster name to search
            CLUSTER_SEARCH_NAME = f"{PROJECT}-{ENVIRONMENT}-rds-cluster-{REGION}"

            #Create a secret manager client
            secrets_manager_client = session.client('secretsmanager', region_name=REGION)

            #Retrieve secrets with the specified prefix
            response = secrets_manager_client.list_secrets(
                Filters=[
                    {'Key': 'name', 'Values': [SECRET_NAME_PREFIX]}
                ]
            )
            matching_secret_names = [secret for secret in response['SecretList'] if secret['Name'].startswith(SECRET_NAME_PREFIX)]

            if not matching_secret_names:
                print(f"No primary secret found for environment {ENVIRONMENT}..!")
                exit()
            else:
                print(f"Primary secret found secret found for environment {ENVIRONMENT}. Proceeding....")

            DB_INST_SECRET_NAME = matching_secret_names[0]['Name']

            #Retrieve the secret values
            try:
                get_secret_value_response = secrets_manager_client.get_secret_value(
                    SecretId=DB_INST_SECRET_NAME
                )
                secret_values_json = get_secret_value_response['SecretString']
            except secrets_manager_client.exceptions.ResourceNotFoundException as e:
                print(f"Error Retrieving the secret values: {e}")
                exit()

            #Parse the JSON response to extract the username and password
            secret_values = json.loads(secret_values_json)
            DB_INST_USERNAME = secret_values['username']
            DB_INST_PASSWORD = secret_values['password']

            #Define secret values for the readonly user
            secret_values = {
                USERNAME_KEY: READONLY_USER,
                PASSWORD_KEY: READONLY_PASSWORD
            }

            try:
                # Check if the secret exists
                secret_metadata = secrets_manager_client.describe_secret(SecretId=SECRET_NAME)
                print(f"Secret '{SECRET_NAME}' already exists! Updating key-value pairs...")

                # Update the secret with new key-value pairs
                secrets_manager_client.update_secret(
                    SecretId=SECRET_NAME,
                    SecretString=json.dumps(secret_values)
                )
                print(f"Secret '{SECRET_NAME}' updated with new key-value pairs.")

            except secrets_manager_client.exceptions.ResourceNotFoundException:
                # If the secret does not exist, create a new one
                print(f"Secret '{SECRET_NAME}' does not exist! Creating a new secret...")

                try:
                    # Create the new secret
                    secrets_manager_client.create_secret(
                        Name=SECRET_NAME,
                        SecretString=json.dumps(secret_values),
                        Description='Read only secret associated with primary RDS DB cluster'
                    )
                    print(f"Secret '{SECRET_NAME}' created and key-value pairs pushed.")
                except Exception as e:
                    print(f"An error occurred while creating the secret: {e}")
                    exit()

            except Exception as e:
                print(f"An error occurred while creating or updating the secret: {e}")
                exit()


            #Create a Boto3 RDS client
            rds_client = session.client('rds', region_name=REGION)
            try:
                #Describe RDS clusters and extract the cluster endpoint
                response = rds_client.describe_db_clusters(
                    DBClusterIdentifier=CLUSTER_SEARCH_NAME
                )
                db_clusters = response['DBClusters']
                if db_clusters:
                    DB_CLUSTER_ENDPOINT = db_clusters[0]['Endpoint']
                    print(f"DB Cluster Endpoint found for: '{CLUSTER_SEARCH_NAME}'")
                else:
                    print(f"No DB cluster found with the identifier: '{CLUSTER_SEARCH_NAME}'")
            except Exception as e:
                print(f"An error occurred while describing RDS clusters: {e}")

            #Connect to DB and test the connection
            try:
                connection = mysql.connector.connect(
                    host=DB_CLUSTER_ENDPOINT,
                    port=DB_PORT,
                    user=DB_INST_USERNAME,
                    password=DB_INST_PASSWORD
                )
                print("MySQL connection: OK")
            except mysql.connector.Error as err:
                print(f"MySQL connection: Fail\n{err}")
                exit()
            finally:
                if 'connection' in locals() and connection.is_connected():
                    connection.close()

            #Check if the user already exists
            try:
                connection = mysql.connector.connect(
                    host=DB_CLUSTER_ENDPOINT,
                    port=DB_PORT,
                    user=DB_INST_USERNAME,
                    password=DB_INST_PASSWORD
                )
                cursor = connection.cursor(dictionary=True)
                cursor.execute(f"SELECT user FROM mysql.user WHERE user='{READONLY_USER}'")
                existing_user = cursor.fetchone()

                if existing_user and existing_user['user'] == READONLY_USER:
                    print(f"User '{READONLY_USER}' already exists for RDS db instance, Updating the credentials.")
                    cursor.execute(f"ALTER USER '{READONLY_USER}'@'%' IDENTIFIED BY '{READONLY_PASSWORD}'")
                    print(f"User'{READONLY_USER}' Updated for RDS db instance in environment {ENVIRONMENT}.")
                else:
                    #Create read-only user
                    cursor.execute(f"CREATE USER '{READONLY_USER}'@'%' IDENTIFIED BY '{READONLY_PASSWORD}'")
                    cursor.execute(f"GRANT SELECT ON *.* TO '{READONLY_USER}'@'%'")
                    cursor.execute("FLUSH PRIVILEGES")
                    connection.commit()
                    print(f"User '{READONLY_USER}' created for RDS db instance in environment {ENVIRONMENT}.")

            except mysql.connector.Error as err:
                print(f"An error occured while Creating or Updating the '{READONLY_USER}': {err}")
            finally:
                if 'connection' in locals() and connection.is_connected():
                    cursor.close()
                    connection.close()       

    except Exception as e:
        print(f"Error occurred while assuming the session for environment {ENVIRONMENT}: {e}")                    


