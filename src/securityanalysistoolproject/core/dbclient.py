'''dbclient'''
import json
import time
import urllib3
import requests
from core.logging_utils import LoggingUtils
from core import parser as pars
import re
import threading
from enum import Enum
from core.account_auth import AccountAuth, ServiceCredentialSettings

urllib3.disable_warnings(category = urllib3.exceptions.InsecureRequestWarning)

LOGGR=None

if LOGGR is None:
    LOGGR = LoggingUtils.get_logger()

# Service-credential sign-ins, shared by every SatDBClient built for the same
# account and service principal, so the cloud token is minted once per run rather
# than once per workspace client.
_SERVICE_CREDENTIAL_AUTHS = {}
_SERVICE_CREDENTIAL_AUTHS_LOCK = threading.Lock()

class PatternType(Enum):
    PATTERN_1 = 1  # dict with 1 list of dicts
    PATTERN_2 = 2  # Dict with multiple lists of dicts
    PATTERN_3 = 3  # dict with 1 or more dicts
    PATTERN_4 = 4  # list with dicts


class SatDBClient:
    """
    Rest API Wrapper for Databricks APIs
    """
    # set of http error codes to throw an exception if hit. Handles client and auth errors
    http_error_codes = [401, 403]

    def __init__(self, inp_configs):
        self._inp_configs = inp_configs
        configs = pars.parse_input_jsonargs(inp_configs)
        self._configs=configs
        self._workspace_id = configs['workspace_id']
        self._raw_url = configs['url'].strip()
        self._url=self._raw_url
        self._account_id = configs['account_id'].strip()
        self._cloud_type = self.parse_cloud_type()
        self._verbosity = LoggingUtils.get_log_level(configs['verbosity'])
        LoggingUtils.set_logger_level(self._verbosity)
        self._cluster_id=configs['clusterid'].strip()
        self._token = ''
        #self._raw_token = '' #for gcp this was populated in bootstrap notebook. Not anymore.
        # mastercreds not used anymore
        self._proxies = configs.get('proxies', {})
        #self._use_sp_auth = True #always use sp auth by default
        self._maxpages = configs['maxpages'] #max pages to fetch in paginated calls
        self._timebetweencalls = configs['timebetweencalls'] #seconds to wait between paginated calls
        #common for all clouds
        #AWS and GCP pass in secret generated in accounts console
        #Azure pass in secret generated in azure portal
        self._client_id = configs['client_id'].strip()
        self._client_secret = configs['client_secret'].strip()

        # Check if accounts_console URL is explicitly provided
        # (required for staging, DoD, and other non-standard environments)
        accounts_console = configs.get('accounts_console', '').strip()
        if accounts_console:
            self._ACCTURL = accounts_console.rstrip('/')
            LOGGR.info(f"Using provided accounts_console URL: {self._ACCTURL}")
        else:
            # Construct account URL from workspace URL domain
            # Works for standard (.com), GovCloud (.us), and DoD IL5 (.mil).
            # DoD uses the distinct 'accounts-dod' prefix; others use 'accounts'.
            domain = pars.get_domain(self._raw_url)
            if 'aws' in self._cloud_type:
                self._ACCTURL = ("https://accounts-dod.cloud.databricks.mil"
                                 if domain == 'mil'
                                 else f"https://accounts.cloud.databricks.{domain}")
            elif "gcp" in self._cloud_type:
                self._ACCTURL = f"https://accounts.gcp.databricks.{domain}"
            elif 'azure' in self._cloud_type:
                self._ACCTURL = f"https://accounts.azuredatabricks.{domain}"

        # Azure authenticates with Databricks OAuth (M2M), exactly like AWS and
        # GCP -- no Microsoft Entra / MSAL / tenant, and no Azure Resource Manager
        # calls. SAT only reads the Databricks account and workspace APIs, which
        # accept Databricks-issued OAuth tokens, so no Azure management URL,
        # subscription id, or tenant id is needed.

        # With a Unity Catalog service credential stored (the 'service-credential'
        # UC secret), SAT signs in with no OAuth secret; see core/account_auth.py.
        self._account_auth = self._service_credential_auth(configs.get('service_credential', ''))

    def _service_credential_auth(self, stored):
        '''AccountAuth for the service-credential sign-in, or None for the OAuth secret.'''
        stored = (stored or '').strip()
        if not stored:
            return None
        key = (self._cloud_type, self._ACCTURL, self._account_id, self._client_id, stored)
        with _SERVICE_CREDENTIAL_AUTHS_LOCK:
            auth = _SERVICE_CREDENTIAL_AUTHS.get(key)
            if auth is None:
                auth = AccountAuth(cloud=self._cloud_type, account_host=self._ACCTURL,
                                   account_id=self._account_id, client_id=self._client_id,
                                   service_credential=ServiceCredentialSettings.parse(stored),
                                   proxies=self._proxies)
                _SERVICE_CREDENTIAL_AUTHS[key] = auth
        return auth


    def _update_token_master(self,endpoint=None):
        '''update token master in http header'''
        '''endpoint passed for azure since some go to accounts and some to azure mgmt'''
        LOGGR.info("in _update_token_master")
        #self._url=self._raw_url
        if self._account_auth is not None:
            self._url = self._ACCTURL
            self._token = self._account_auth.headers()
            LOGGR.info('Master Account Token Updated (service credential)!')
            return
        if(self._cloud_type == 'gcp'):
            self._url=self._ACCTURL
            oauth = self.getGCPTokenwithOAuth(True, self._client_id, self._client_secret)
            self._token = {
                "Authorization": f"Bearer {oauth}",
                "User-Agent": "databricks-sat/0.1.0"
            } 
            #LOGGR.info(f'GCP self._token {oauth}')
        elif(self._cloud_type == 'azure'):
            self._url=self._ACCTURL
            oauth = self.getAzureTokenwithOAuth(True, self._client_id, self._client_secret)
            self._token = {
                "Authorization": f"Bearer {oauth}",
                "User-Agent": "databricks-sat/0.1.0"
            }
        elif (self._cloud_type == 'aws'):     #AWS
            self._url = self._ACCTURL #url for accounts api
            oauth = self.getAWSTokenwithOAuth(True, self._client_id, self._client_secret)
            self._token = {
                "Authorization": f"Bearer {oauth}",
                "User-Agent": "databricks-sat/0.1.0"
            } 
        LOGGR.info(f'Master Account Token Updated!')

    def _update_token(self,endpoint=None):
        '''update token in http header'''
        '''endpoint passed for azure since some go to accounts and some to azure mgmt'''
        #only use the sp auth workflow
        #self._url=self._raw_url #accounts api uses a different url
        LOGGR.info("in _update_token")
        self._url=self._raw_url
        if self._account_auth is not None:
            self._token = self._account_auth.headers(self._raw_url)
            LOGGR.info('Token Updated (service credential)!')
            return
        if self._cloud_type == 'aws':
            oauth = self.getAWSTokenwithOAuth(False, self._client_id, self._client_secret)
            self._token = {
                "Authorization": f"Bearer {oauth}",
                "User-Agent": "databricks-sat/0.1.0"
            } 
        elif self._cloud_type == 'azure':
            oauth = self.getAzureTokenwithOAuth(False, self._client_id, self._client_secret)
            self._token = {
            "Authorization": f"Bearer {oauth}",
            "User-Agent": "databricks-sat/0.1.0"
            }
        elif self._cloud_type == 'gcp':
            oauth = self.getGCPTokenwithOAuth(False, self._client_id, self._client_secret)
            self._token = {
            "Authorization": f"Bearer {oauth}",
            "User-Agent": "databricks-sat/0.1.0"
            }   
        LOGGR.info(f'Token Updated!')



    def get_temporary_oauth_token(self):
        self._update_token()
        if self._token is None:
            return None
        temptok = self._token.get("Authorization","").split(' ')
        if(len(temptok) > 1):
            return (temptok[1])
        else:
            return None

    
    def test_connection(self, master_acct=False):
        '''test connection to workspace and master account'''
        if master_acct: #master acct may use a different credential
            # All clouds read the Databricks account API for the workspace list.
            self._update_token_master()
            results = requests.get(f'{self._url}/api/2.0/accounts/{self._account_id}/workspaces',
                        headers=self._token, timeout=60, proxies=self._proxies)
        else:
            self._update_token()
            results = requests.get(f'{self._url}/api/2.0/clusters/spark-versions',
                headers=self._token, timeout=60, proxies=self._proxies)
            
        http_status_code = results.status_code
        if http_status_code != 200:
            LOGGR.info("Error. Either the credentials have expired or the \
                    credentials don't have proper permissions. Re-verify secrets")
            LOGGR.info(results.reason)
            LOGGR.info(results.text)
            raise Exception(f'Test connection failed {results.reason}')
        return True


    @staticmethod
    def debugminijson(jsonelem, title=''):
        '''debugging function to print limited json'''
        debugs=json.dumps(jsonelem, indent=1, sort_keys=True)
        LOGGR.debug(f"{title}-=-=-{debugs[:1250]}-=-=-{type(jsonelem)}") 

    @staticmethod
    def getNumLists(resp)->PatternType:
        '''
        Used to check if the response is a satelements type of output.
        We expect one list in the response. 
        {'key':['key1':'value1']}
        If not, return the whole response as a satelements

        '''
        numlists=0
        numdicts=0

        # #moved to get_paginated REMOVE COMMENT AFTER DEC 2025
        # if 'error_code' in resp and 'message' in resp:
        #     LOGGR.debug(f"\t\t\t$error_code={resp['error_code']} {resp['message']}")
        #     return numlists, innerisdict        
        
        # some of the ones which cannot be auto-inferred we put in an exception list.
        # exceptionlist=['/budget-policies/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-']
        # for srch in exceptionlist:
        #     if re.search(srch, endpoint) is not None:
        #         LOGGR.debug(f"explicit match found... returning 0, False")
        #         return numlists, innerisdict

        if isinstance(resp, list): # some like in accounts return a list as outer
            LOGGR.debug(f"\t\t\tPattern4")
            return PatternType.PATTERN_4

        bfoundschemas=False
        for ielem in resp:
            #ignore schema list as in scim.groups or scim.users      
            if ielem == 'schemas':
                bfoundschemas=True
            if isinstance(resp[ielem], list): 
                numlists+=1
            if isinstance(resp[ielem], dict):
                numdicts+=1

        #somethings like uc.get_systemschemas return only schemas this is valid dont touch these.        
        if bfoundschemas and numlists > 1:
            numlists -= 1
            resp.pop('schemas') #remove schemas from solution to make it a PATTERN_1

        
        LOGGR.debug(f"\t\t\t$numlists={numlists} $numdict={numdicts}") 
 
        if numlists == 1 and numdicts == 0:
            LOGGR.debug(f"\t\t\tPattern1")
            return PatternType.PATTERN_1
        if numlists > 1 and numdicts == 0:
            LOGGR.debug(f"\t\t\tPattern2")
            return PatternType.PATTERN_2
        LOGGR.debug(f"\t\t\tPattern3")
        return PatternType.PATTERN_3        
 
    @staticmethod
    def getRespArray(resp):
        '''
        if the response contains one list we are in the majority situation. 
        return a elementname, list
        '''

        arrdict=[]
        #dont think this should ever happen. As it is handled in get_paginated
        if not resp:
            emptydict={}
            arrdict.append(emptydict)
            return 'satelements', arrdict
        patterntype = SatDBClient.getNumLists(resp)

        #SatDBClient.debugminijson(resp, "getRespArray")
        if patterntype==PatternType.PATTERN_1 : #one list and within list we have a dict
            for ielem in resp:
                if isinstance(resp[ielem], list): 
                    LOGGR.debug(f"\t\tgetRespArray-{len(resp[ielem])}") #getRespArray-20-type-<class 'dict'>
                    if len(resp[ielem]) > 0:
                        LOGGR.debug(f"\t\tgetRespArray-type-{type(resp[ielem][0])}")
                    return ielem, resp[ielem]
                
        if patterntype==PatternType.PATTERN_2 or patterntype==PatternType.PATTERN_3:
            arrdict.append(resp)
            return 'satelements', arrdict
        if patterntype==PatternType.PATTERN_4: 
            return 'satelements', resp #return the list as is
        

  
    # tuple with dict ({elem:[..]}, http_status_code)
    @staticmethod
    def flatten(nestarr):
        flatarr=[]
        flatelem=''
        flathttpstatuscode=200
        #SatDBClient.debugminijson(nestarr, "flattennestarr")
        LOGGR.debug(f"\t\t*flatten1-{len(nestarr)}-type-{type(nestarr)}") #flatten1-10-type-<class 'list'>
        if(len(nestarr) > 0):
            LOGGR.debug(f"\t\t*flatten2-{len(nestarr[0])}-type-{type(nestarr[0])}") #flatten2-2-type-<class 'tuple'>
        for tup_elem in nestarr:
            for dictkey in tup_elem[0]:
                if flatelem and flatelem != dictkey:
                    LOGGR.debug(f"\t\t*different keys detected {flatelem}-{dictkey}")
                flatelem=dictkey
                flathttpstatuscode=tup_elem[1]
                LOGGR.debug(f"\t\t*flatten3-{len(tup_elem[0][dictkey])}-type-{type(tup_elem[0][dictkey])}") #flatten3-20-type-<class 'list'>
                flatarr.append(tup_elem[0][dictkey]) #append lists
        flatarr_1 = [fl0 for xs in flatarr for fl0 in xs] #flatten list of lists.

        LOGGR.debug(f"\t\t*flatten4-{len(flatarr_1)}-type-{type(flatarr_1)}")
        if len(flatarr_1)>0:
            LOGGR.debug(f"type-{type(flatarr_1[0])}") #flatten4-200-type-<class 'list'>-type-<class 'dict'>
        return flatelem, flatarr_1, flathttpstatuscode
    
    #return dictionary of elem and list of values
    def get_paginated(self, endpoint, reqtype="get", json_params=None, files_json=None, is_paginated=False):
        NUM_PAGES=10 #throttle as needed
        resultsArray=[]
        elementName=''
        for i in range(self._maxpages):
            LOGGR.debug(f"{endpoint}---{json_params}")
            if 'get' in reqtype:
                raw_results = requests.get(endpoint, headers=self._token, params=json_params, timeout=60, proxies=self._proxies)
                time.sleep(self._timebetweencalls) #throttle otherwise gives a too many requests error
            elif 'post' in reqtype:
                if json_params is None:
                    LOGGR.info("Must have a payload in json_args param.")
                if files_json:
                    raw_results = requests.post(endpoint, headers=self._token,
                                                data=json_params, files=files_json, timeout=60, proxies=self._proxies)
                else:
                    raw_results = requests.post(endpoint, headers=self._token,
                                                json=json_params, timeout=60, proxies=self._proxies)
            elif 'put' in reqtype:
                if json_params is None:
                    LOGGR.info("Must have a payload in json_args param.")                
                raw_results = requests.put(endpoint, headers=self._token,
                                        json=json_params, timeout=60, proxies=self._proxies)                    
            elif 'patch' in reqtype:
                if json_params is None:
                    LOGGR.info("Must have a payload in json_args param.")                
                raw_results = requests.patch(endpoint, headers=self._token,
                                json=json_params, timeout=60, proxies=self._proxies)   

            http_status_code = raw_results.status_code
            if http_status_code in SatDBClient.http_error_codes:
                errtext = ''
                errmesg = ''
                errtext= raw_results.text if raw_results.text else ''
                errmesg = raw_results.reason if raw_results.reason else ''
                
                LOGGR.debug(f"Error: request1 failed with code {http_status_code}\n{errtext}\n{errmesg}")
                raise Exception(f"Error: request failed with code {http_status_code}--{errtext}--{errmesg}")
            results = raw_results.json()
            
            #check if resp is error message. Added Aug 3. 
            if 'error_code' in results and 'message' in results:
                errtext = ''
                errmesg = ''
                errtext= raw_results.text if raw_results.text else ''
                errmesg = raw_results.reason if raw_results.reason else ''
                LOGGR.debug(f"Error: request2 failed with code {http_status_code}\n{errtext}\n{errmesg}")
                raise Exception(f"Error: request failed with code {http_status_code}--{errtext}--{errmesg}")

            if not results:
                LOGGR.debug(f"\t\tEmpty result. Breaking out of loop.")
                break

            #with GCP an empty result with only prev_page_token is returned.
            if len(results)==1 and "prev_page_token" in results:
                LOGGR.debug(f"\t\tEmpty result with prev_page_token. Breaking out of loop.")
                break

            #do not keep this on. only for debug testing
            #LOGGR.debug('pag - start -------------')
            #LOGGR.debug(json.dumps(results, indent=4, sort_keys=True)) #for debug
            #SatDBClient.debugminijson(results, "get_paginated1") #for debug
            #LOGGR.debug('pag - end -------------')

            elementName, resultsArray=SatDBClient.getRespArray(results)
            retdict={elementName:resultsArray}
            yield (retdict, http_status_code)
            
            #for debug.
            #LOGGR.debug(f'\t\tyielding-{retdict}')
            
            if http_status_code < 200 or http_status_code > 299:
                break
            
            if not is_paginated: #not paginated
                break
            
            if 'next_page_token' not in results or not results['next_page_token']: #first condition should not happen. But assume end.
                #LOGGR.debug(f'\t\t{json.dumps(results, indent=4, sort_keys=True)}')
                break

            if json_params is None:
                json_params = {}
            page_token=results['next_page_token']
            json_params.update({'page_token':page_token})

   

    @staticmethod
    def ispaginatedCall(endpoint):
        paginatedurls = [
            '/api/2.0/accounts/.+/federationPolicies',
            '/api/2.0/accounts/.+/network-connectivity-configs',
            '/api/2.0/accounts/.+/network-connectivity-configs/.+/private-endpoint-rules',
            '/api/2.0/accounts/.+/servicePrincipals/.+/credentials/secrets',
            '/api/2.0/accounts/.+/oauth2/custom-app-integrations',
            '/api/2.0/accounts/.+/oauth2/published-app-integrations',
            '/api/2.0/apps',
            '/api/2.0/apps/.+/deployments',
            '/api/2.0/clean-rooms',
            '/api/2.0/clean-rooms/.+/runs',
            '/api/2.0/fs/directories/.+',
            '/api/2.0/lakeview/dashboards',
            '/api/2.0/lakeview/dashboards/.+/schedules',
            '/api/2.0/lakeview/dashboards/.+/schedules/.+/subscriptions',
            '/api/2.0/marketplace-exchange/exchanges-for-listing',
            '/api/2.0/marketplace-exchange/filters',
            '/api/2.0/marketplace-exchange/listings-for-exchange',
            '/api/2.0/marketplace-provider/providers'
            '/api/2.0/marketplace-provider/files',
            '/api/2.0/marketplace-provider/listings',
            '/api/2.0/marketplace-provider/personalization-requests',
            '/api/2.0/mlflow/artifacts/list',
            '/api/2.0/mlflow/experiments/list',
            '/api/2.0/mlflow/registered-models/list',
            '/api/2.0/mlflow/registry-webhooks/list',
            '/api/2.0/mlflow/runs/search',
            '/api/2.0/pipelines',
            '/api/2.0/pipelines/.+/events',
            '/api/2.0/pipelines/.+/updates',
            '/api/2.0/policies/clusters/list-compliance',
            '/api/2.0/policies/jobs/list-compliance',
            '/api/2.0/policy-families',
            '/api/2.0/repos',
            '/api/2.0/sql/history/queries',
            '/api/2.0/vector-search/endpoints',
            '/api/2.0/vector-search/indexes',
            '/api/2.0/vector-search/indexes/.+/query', #not used
            '/api/2.0/vector-search/indexes/.+/query-next-page', #not used
            '/api/2.1/accounts/.+/budget-policies',
            '/api/2.1/clusters/events',
            '/api/2.1/clusters/list',
            '/api/2.1/marketplace-consumer/installations',
            '/api/2.1/marketplace-consumer/listings',
            '/api/2.1/marketplace-consumer/listings/.+/content',
            '/api/2.1/marketplace-consumer/listings/.+/fulfillments',
            '/api/2.1/marketplace-consumer/listings/.+/installations',
            '/api/2.1/marketplace-consumer/personalization-requests',
            '/api/2.1/marketplace-consumer/providers',
            '/api/2.1/unity-catalog/bindings/.+/.+',
            '/api/2.1/unity-catalog/catalogs',
            '/api/2.1/unity-catalog/connections',
            '/api/2.1/unity-catalog/credentials'
            '/api/2.1/unity-catalog/external-locations',
            '/api/2.1/unity-catalog/functions',
            '/api/2.1/unity-catalog/metastores/.+/systemschemas',#not used
            '/api/2.1/unity-catalog/models',
            '/api/2.1/unity-catalog/models/.+/versions',
            '/api/2.1/unity-catalog/providers',
            '/api/2.1/unity-catalog/recipients',
            '/api/2.1/unity-catalog/recipients/.+/share-permissions',
            '/api/2.1/unity-catalog/schemas',
            '/api/2.1/unity-catalog/tables',
            '/api/2.1/unity-catalog/volumes',
            '/api/2.2/jobs/get',
            '/api/2.2/jobs/list',
            '/api/2.2/jobs/runs/get',
            '/api/2.2/jobs/runs/list'
            ]
        for url in paginatedurls:
            if re.search(url, endpoint, flags=re.IGNORECASE) is not None:
                LOGGR.debug("Paginated call...")
                return True
        return False

    '''
    http_req => get_paginated and flatten
    get_paginated => getRespArray
    getRespArray => getNumLists
    '''

    def http_req(self, http_type, endpoint, json_params, version='2.0', files_json=None, master_acct=False):
        '''helpers for http post put patch'''
        LOGGR.debug(f"endpoint -> {endpoint}")
        if master_acct:
            self._update_token_master(endpoint)
        else:
            self._update_token(endpoint)

        # Every cloud, account and workspace, reads the Databricks REST API.
        full_endpoint = f"{self._url}/api/{version}{endpoint}"

        LOGGR.debug(f"http type endpoint -> {http_type}: {full_endpoint}")
        is_paginated = True if SatDBClient.ispaginatedCall(full_endpoint)== True else False
        respageslst = list(self.get_paginated(full_endpoint, http_type, json_params, files_json, is_paginated))
        
        if respageslst is None or not respageslst:
            LOGGR.debug(f"get1-empty response")
            return {'satelements': [], 'http_status_code': 200} #return empty list if no results
        LOGGR.debug(f"get1-{len(respageslst)}-type-{type(respageslst)}-type-{type(respageslst[0])}") #get1-10-type-<class 'list'>-type-<class 'tuple'>
            
        if len(respageslst) > 0:
            LOGGR.debug(f"get1-type-{type(respageslst[0])}")
        for i in respageslst:
            LOGGR.debug(f"get2-{len(i)}-type-{type(i)}") #get2-2-type-<class 'tuple'>
            if len(i) > 0:
                LOGGR.debug(f"get2-{len(i[0])}-{type(i[0])}")
        reselement, resflattenpages, http_status_code = SatDBClient.flatten(respageslst)
        LOGGR.debug(f"get3-{len(resflattenpages)}") #get3-200
        #--------remove for non debug (start)------------
        #SatDBClient.debugminijson(resflattenpages, "l1resflattenpages")
        #print(f"l2-{len(resflattenpages[0])}-type-{type(resflattenpages[0])}")
        #SatDBClient.debugminijson(resflattenpages[0], "l2resflattenpages")
        #-------remove for non debug (end)------------
        results = {reselement:resflattenpages, 'http_status_code': http_status_code}
        return results

    def get(self, endpoint, json_params=None, version='2.0', master_acct=False):
        '''get'''
        return self.http_req('get', endpoint, json_params, version, None, master_acct) 
   

    def post(self, endpoint, json_params, version='2.0', files_json=None, master_acct=False):
        '''post'''
        return self.http_req('post', endpoint, json_params, version, files_json, master_acct)

    def put(self, endpoint, json_params, version='2.0', master_acct=False):
        '''put'''
        return self.http_req('put', endpoint, json_params, version, None, master_acct)

    def patch(self, endpoint, json_params, version='2.0', master_acct=False):
        '''patch'''
        return self.http_req('patch', endpoint, json_params, version, None, master_acct)


    def get_execution_context(self):
        '''execute with context'''
        self._update_token()
        LOGGR.debug("Creating remote Spark Session")

        cid=self._cluster_id
        #time.sleep(5)
        ec_payload = {"language": "python",
                    "clusterId": cid}
        ec_var = self.post('/contexts/create', json_params=ec_payload, version="1.2").get('satelements',[])
        ec_id=None
        ec_id = ec_var[0].get('id', None)
        if ec_id is None:
            LOGGR.info('Get execution context failed...')
            LOGGR.info(ec_var)
            raise Exception("Remote session error. Cluster may not be started.")
        return ec_id


    def submit_command(self, ec_id, cmd):
        '''submit a command '''
        self._update_token()
        cid=self._cluster_id
        # This launches spark commands and print the results. We can pull out the text results from the API
        command_payload = {'language': 'python',
                        'contextId': ec_id,
                        'clusterId': cid,
                        'command': cmd}
        command = self.post('/commands/execute',
                            json_params=command_payload,
                            version="1.2").get('satelements',[])
        com_id = command[0].get('id', None)
        if com_id is None:
            LOGGR.error(command)
        # print('command_id : ' + com_id)
        result_payload = {'clusterId': cid, 'contextId': ec_id, 'commandId': com_id}

        resp = self.get('/commands/status', json_params=result_payload, version="1.2").get('satelements',[])
        resp = resp[0]
        is_running = self.get_key(resp, 'status')

        # loop through the status api to check for the 'running' state call and sleep 1 second
        while (is_running == "Running") or (is_running == 'Queued'):
            resp = self.get('/commands/status', json_params=result_payload, version="1.2").get('satelements', [])
            resp=resp[0]
            is_running = self.get_key(resp, 'status')
            time.sleep(1)
        _ = self.get_key(resp, 'status')
        end_results = self.get_key(resp, 'results')
        if end_results.get('resultType', None) == 'error':
            LOGGR.error(end_results.get('summary', None))
            raise Exception("Error in Submit Command")
        return end_results


    @staticmethod
    def get_key(http_resp, key_name):
        '''get key from json of response'''
        value = http_resp.get(key_name, None)
        if value is None:
            raise ValueError('Unable to find key ' + key_name)
        return value

    def whoami(self):
        """
        get current user userName from SCIM API
        :return: username string
        """
        user_name = self.get('/preview/scim/v2/Me').get('userName')
        return user_name


    def get_url(self):
        '''getter - url'''
        return self._url

    def get_latest_spark_version(self):
        '''get the latest spark version. used for connection test'''
        versions = self.get('/clusters/spark-versions')['versions']
        v_sorted = sorted(versions, key=lambda i: i['key'], reverse=True)
        for vsparkver in v_sorted:
            img_type = vsparkver['key'].split('-')[1][0:5]
            if img_type == 'scala':
                return vsparkver


    def get_cloud_type(self):
        '''return cloud type'''
        return self._cloud_type

    def parse_cloud_type(self):
        '''parse cloud type'''
        cloudtype=''
        if 'azuredatabricks.net' in self._raw_url:
            cloudtype='azure'
        if 'cloud.databricks' in self._raw_url:
            cloudtype='aws'
        if 'gcp.databricks' in self._raw_url:
            cloudtype='gcp'
        return cloudtype

    def getAzureTokenwithOAuth(self, baccount, client_id, client_secret):
        '''generates a Databricks OAuth (M2M) token for Service Principal auth'''
        '''baccount if generating for account. False for workspace'''
        # Azure uses Databricks OAuth, same as AWS/GCP: the Databricks account and
        # workspace APIs accept Databricks-issued tokens, so there is no Microsoft
        # Entra / MSAL step and no tenant id. The service principal needs a
        # Databricks OAuth secret (generated in the Databricks account console).
        response = None
        user_pass = (client_id, client_secret)
        oidc_token = {
            "User-Agent": "databricks-sat/0.1.0"
        }
        json_params = {
            "grant_type": "client_credentials",
            "scope": "all-apis"
        }

        if baccount is True:
            full_endpoint = f"{self._ACCTURL}/oidc/accounts/{self._account_id}/v1/token" #url for accounts api
        else: #workspace
            full_endpoint = f'{self._raw_url}/oidc/v1/token'

        LOGGR.debug(f"getAzureTokenwithOAuth {full_endpoint} {json_params} {oidc_token}")
        response = requests.post(full_endpoint, headers=oidc_token,
                                    auth=user_pass, data=json_params, timeout=60, proxies=self._proxies)

        if response is not None and response.status_code == 200:
            return response.json()['access_token']
        # Fail loudly instead of returning None (see getAWSTokenwithOAuth): a None
        # token becomes an "Authorization: Bearer None" header that the API rejects
        # with a misleading 401, masking the real token-mint failure.
        status = response.status_code if response is not None else 'no response'
        body = response.text if response is not None else ''
        LOGGR.error(f"Azure OAuth token mint failed (status {status}): {body}")
        raise Exception(f"Failed to mint Azure OAuth token (status {status})--{body}")


    def getAWSTokenwithOAuth(self, baccount, client_id, client_secret):
        '''generates OAuth token for Service Principal authentication flow'''
        '''baccount if generating for account. False for workspace'''
        response = None
        user_pass = (client_id, client_secret)
        oidc_token = {
            "User-Agent": "databricks-sat/0.1.0"
        }
        json_params = {
            "grant_type": "client_credentials",
            "scope": "all-apis"
        }
              
        if baccount is True:
            full_endpoint = f"{self._ACCTURL}/oidc/accounts/{self._account_id}/v1/token" #url for accounts api  
        else: #workspace
            full_endpoint = f'{self._raw_url}/oidc/v1/token'

        response = requests.post(full_endpoint, headers=oidc_token,
                                    auth=user_pass, data=json_params, timeout=60, proxies=self._proxies)

        if response is not None and response.status_code == 200:
            return response.json()['access_token']
        # Fail loudly instead of returning None. A None token becomes an
        # "Authorization: Bearer None" header downstream, which the API rejects
        # with a confusing 401 "Credential was not sent or was of an unsupported
        # type for this API" that hides the real cause (e.g. a throttled or
        # rejected token-mint call).
        status = response.status_code if response is not None else 'no response'
        body = response.text if response is not None else ''
        LOGGR.error(f"AWS OAuth token mint failed (status {status}): {body}")
        raise Exception(f"Failed to mint AWS OAuth token (status {status})--{body}")

    def getGCPTokenwithOAuth(self, baccount, client_id, client_secret):
        '''generates OAuth token for Service Principal authentication flow'''
        '''baccount if generating for account. False for workspace'''
        response = None
        user_pass = (client_id, client_secret)
        oidc_token = {
            "User-Agent": "databricks-sat/0.1.0"
        }
        json_params = {
            "grant_type": "client_credentials",
            "scope": "all-apis"
        }
              
        if baccount is True:
            full_endpoint = f"{self._ACCTURL}/oidc/accounts/{self._account_id}/v1/token" #url for accounts api  
        else: #workspace
            full_endpoint = f'{self._raw_url}/oidc/v1/token'

        LOGGR.debug(f"getGCPTokenwithOAuth {full_endpoint} {json_params} {oidc_token}")
        response = requests.post(full_endpoint, headers=oidc_token,
                                    auth=user_pass, data=json_params, timeout=60, proxies=self._proxies)

        if response is not None and response.status_code == 200:
            return response.json()['access_token']
        # Fail loudly instead of returning None (see getAWSTokenwithOAuth): a None
        # token becomes an "Authorization: Bearer None" header that the API rejects
        # with a misleading 401, masking the real token-mint failure.
        status = response.status_code if response is not None else 'no response'
        body = response.text if response is not None else ''
        LOGGR.error(f"GCP OAuth token mint failed (status {status}): {body}")
        raise Exception(f"Failed to mint GCP OAuth token (status {status})--{body}")


#----------------------------------------------------
# notes
#----------------------------------------------------
# pattern 1 - Dict with 1 list of dicts.
# {
#   "apps": [
#     {
#       "client_id": "string",
#       ...
#   ],
#   "next_page_token": "string"
# }

#pattern 2 Dict with multiple lists of dicts
# {
#   "active": true,
#   "applicationId": "97ab27fa-30e2-43e3-92a3-160e80f4c0d5",
#   "displayName": "etl-service",
#   "entitlements": [
#     {
#       "$ref": "string",
#       "display": "string",
#       "primary": true,
#       "type": "string",
#       "value": "string"
#     }
#   ],
#   "externalId": "string",
#   "groups": [
#     {
#       "$ref": "string",
#       "display": "string",
#       "primary": true,
#       "type": "string",
#       "value": "string"
#     }
#   ],
#   "id": "string",
#   "roles": [
#     {
#       "$ref": "string",
#       "display": "string",
#       "primary": true,
#       "type": "string",
#       "value": "string"
#     }
#   ],
#   "schemas": [
#     "urn:ietf:params:scim:schemas:core:2.0:ServicePrincipal"
#   ]
# }

# pattern 3 dict with one dict
# {
#   "log_delivery_configuration": {
#     "account_id": "449e7a5c-69d3-4b8a-aaaf-5c9b713ebc65",
#     ...
#     "delivery_start_time": "string",
#     "log_delivery_status": {
#       "last_attempt_time": "string",
#       "last_successful_attempt_time": "string",
#       "message": "string",
#       "status": "CREATED"
#     },
#     "log_type": "BILLABLE_USAGE",
#     ....
#     "workspace_ids_filter": [
#       0
#     ]
#   }
# }

# pattern 3.1 dict with multiple dicts.
# {
#   "account_id": "449e7a5c-69d3-4b8a-aaaf-5c9b713ebc65",
#   "aws_region": "string",
#   "creation_time": 0,
#   "credentials_id": "c7814269-df58-4ca3-85e9-f6672ef43d77",
#   "custom_tags": {
#     "property1": "string",
#     "property2": "string"
#   },
#   "custom_attribs": {
#     "property1": "string",
#     "property2": "string"
#   },
#   "deployment_name": "string",
#   ....
#   "workspace_status_message": "Workspace resources are being set up."
# }

# pattern 4 List with 1 or more dicts
# [
#   {
#     "account_id": "449e7a5c-69d3-4b8a-aaaf-5c9b713ebc65",
#     "aws_region": "string",
#     "creation_time": 0,
#     "credentials_id": "c7814269-df58-4ca3-85e9-f6672ef43d77",
#     "custom_tags": {
#       "property1": "string",
#       "property2": "string"
#     },
#     "deployment_name": "string",
#      ...
#   }
# ]






#----------------------------------------------------
#old code discard after Dec 2025
#----------------------------------------------------
    # @staticmethod
    # def listdir(f_path):
    #     ls = os.listdir(f_path)
    #     for x in ls:
    #         # remove hidden directories / files from function
    #         if x.startswith('.'):
    #             continue
    #         yield x

    # @staticmethod
    # def walk(f_path):
    #     for my_root, my_subdir, my_files in os.walk(f_path):
    #         # filter out files starting with a '.'
    #         filtered_files = list(filter(lambda x: not x.startswith('.'), my_files))
    #         yield my_root, my_subdir, filtered_files
    # @staticmethod
    # def delete_dir_if_empty(local_dir):
    #     if len(os.listdir(local_dir)) == 0:
    #         os.rmdir(local_dir)


    # @staticmethod
    # def my_map(F, items):
    #     ''''''
    #     to_return = []
    #     for elem in items:
    #         to_return.append(F(elem))
    #     return to_return

    # def get(self, endpoint, json_params=None, version='2.0', master_acct=False):
    #     '''http get helper'''
    #     if master_acct:
    #         self._update_token_master()
    #     else:
    #         self._update_token()


    #     while True:
    #         if self._cloud_type == 'azure' and master_acct: #Azure accounts API format is different
    #             full_endpoint = f"{self._url}/{endpoint}"
    #         else:
    #             full_endpoint = f"{self._url}/api/{version}{endpoint}"
            
    #         LOGGR.debug(f"Get: {full_endpoint}")

    #         if SatDBClient.ispaginatedCall(full_endpoint):
    #             respageslst = list(self.get_paginated(full_endpoint, json_params))
    #             LOGGR.debug(f"get1-{len(respageslst)}-type-{type(respageslst)}-type-{type(respageslst[0])}") #get1-10-type-<class 'list'>-type-<class 'tuple'>
    #             for i in respageslst:
    #                 LOGGR.debug(f"get2-{len(i)}-type-{type(i)}-{len(i[0])}-{type(i[0])}") #get2-2-type-<class 'tuple'>
    #             reselement, resflattenpages = SatDBClient.flatten(respageslst)
    #             LOGGR.debug(f"get3-{len(resflattenpages)}") #get3-200
    #             #SatDBClient.debugminijson(resflattenpages, "l1resflattenpages")
    #             #print(f"l2-{len(resflattenpages[0])}-type-{type(resflattenpages[0])}")
    #             #SatDBClient.debugminijson(resflattenpages[0], "l2resflattenpages")
    #             results = {reselement:resflattenpages}

    #         else:    
    #             if json_params:
    #                 raw_results = requests.get(full_endpoint, headers=self._token, params=json_params, timeout=60, proxies=self._proxies)
    #             else:
    #                 raw_results = requests.get(full_endpoint, headers=self._token, timeout=60, proxies=self._proxies)

    #             http_status_code = raw_results.status_code
    #             if http_status_code in SatDBClient.http_error_codes:
    #                 raise Exception(f"Error: GET request failed with code {http_status_code}\n{raw_results.text}")
    #             results = raw_results.json()
    #             LOGGR.debug(json.dumps(results, indent=4, sort_keys=True))
    #             if isinstance(results, list):
    #                 results = {'elements': results}
    #             results['http_status_code'] = http_status_code
    #         return results

    #    def _update_token_master_old(self):
    #     '''update token master in http header'''
    #     LOGGR.info("in _update_token_master")
    #     if(self._cloud_type == 'gcp'):
    #         self._url = "https://accounts.gcp.databricks.com"  #url for gcp accounts api
    #         self._token = {
    #             "Authorization": f"Bearer {self._master_name}",
    #             "X-Databricks-GCP-SA-Access-Token": f"{self._master_password}",
    #             "User-Agent": "databricks-sat/0.1.0"
    #         }
    #         LOGGR.info(f'GCP self._token {self._token}')
    #     elif(self._cloud_type == 'azure'):
    #         #azure is only oauth to accounts/msmgmt
    #         self._url, self._master_password = self.getAzureToken('msmgmt')
    #         self._token = {
    #             "Authorization": f"Bearer {self._master_password}",
    #             "User-Agent": "databricks-sat/0.1.0"
    #         }
    #     else:     #AWS
    #         self._url = "https://accounts.cloud.databricks.com" #url for accounts api
    #         if (self._use_sp_auth): # Service Principal authentication flow
    #             oauth = self.getAWSTokenwithOAuth(True, self._client_id, self._client_secret)
    #             self._token = {
    #                 "Authorization": f"Bearer {oauth}",
    #                 "User-Agent": "databricks-sat/0.1.0"
    #             } 
    #         else:
    #             LOGGR.info('OAuth flow for master')
    #             user_pass = base64.b64encode(f"{self._master_name}:{self._master_password}".encode("ascii")).decode("ascii")
    #             self._token = {
    #                 "Authorization" : f"Basic {user_pass}",
    #                 "User-Agent": "databricks-sat/0.1.0"
    #             }

    # def _update_token_old(self):
    #     '''update token in http header'''
    #     self._url=self._raw_url #accounts api uses a different url

    #     if self._cloud_type == 'aws' and self._use_sp_auth is True:# AWS Service Principal authentication flow
    #         LOGGR.info("OAuth flow for workspace")
    #         oauth = self.getAWSTokenwithOAuth(False, self._client_id, self._client_secret)
    #         self._token = {
    #             "Authorization": f"Bearer {oauth}",
    #             "User-Agent": "databricks-sat/0.1.0"
    #         } 
    #     elif self._use_mastercreds is False:
    #         self._token = {
    #             "Authorization": f"Bearer {self._raw_token}",
    #             "User-Agent": "databricks-sat/0.1.0"
    #         }
    #     else: # use master creds for workspaces also
    #         if(self._cloud_type == 'gcp'):
    #             self._token = {
    #             "Authorization": f"Bearer {self._raw_token}",
    #             "User-Agent": "databricks-sat/0.1.0"
    #             }   
    #             LOGGR.info(f'In GCP  self._url {self._url}')
    #         elif (self._cloud_type == 'azure'):
    #             self._raw_token = self.getAzureTokenWithMSAL('dbmgmt')

    #             self._token = {
    #             "Authorization": f"Bearer {self._raw_token}",
    #             "User-Agent": "databricks-sat/0.1.0"
    #             }      
    #         else:    
    #             user_pass = base64.b64encode(f"{self._master_name}:{self._master_password}".encode("ascii")).decode("ascii")
    #             self._token = {
    #                 "Authorization" : f"Basic {user_pass}",
    #                 "User-Agent": "databricks-sat/0.1.0"
    #             }
    #     return None

    # def getAzureTokenwithOAuth(self, baccount):
    #     '''generates OAuth token for Service Principal authentication flow'''
    #     '''baccount if generating for account. False for workspace'''
    #     response = None
    #     print(f'{self._client_id}========{self._client_secret}')
    #     user_pass = (self._client_id,self._client_secret)
    #     oidc_token = {
    #         "User-Agent": "databricks-sat/0.1.0"
    #     }
    #     json_params = {
    #         "grant_type": "client_credentials",
    #         "scope": "all-apis"
    #     }
    #     if baccount in "msmgmt":
    #         full_endpoint = f"https://accounts.azuredatabricks.net/oidc/accounts/{self._account_id}/v1/token" #url for accounts api  
    #     else: #workspace
    #         full_endpoint = f'{self._raw_url}/oidc/v1/token'

    #     response = requests.post(full_endpoint, headers=oidc_token,
    #                                 auth=user_pass, data=json_params, timeout=60, proxies=self._proxies)  

    #     if response is not None and response.status_code == 200:
    #         return response.json()['access_token']
    #     LOGGR.debug(json.dumps(response.json()))
    #     return None