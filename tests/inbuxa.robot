*** Settings ***
Library    SSHLibrary

*** Variables ***
${TEST_HOST}    inbuxa.ns8-ci.test
${TEST_DOMAIN}    ns8-ci.test
${BACKUP_REPO}    inbuxa-ci

*** Test Cases ***
Install Inbuxa Server
    ${output} =    Run    add-module ${IMAGE_URL} 1
    ${result} =    Evaluate    ast.literal_eval($output)    modules=ast
    Set Suite Variable    ${module_id}    ${result}[module_id]

Configure The Server And Check Health
    Run    api-cli run module/${module_id}/configure-module --data '{"host":"${TEST_HOST}","hostname":"${TEST_HOST}","mail_domain":"${TEST_DOMAIN}","http2https":false}'
    Wait Until Keyword Succeeds    1 min    3 sec    Check Health
    Run    curl -fsS -H 'Host: ${TEST_HOST}' http://127.0.0.1/healthz/ready
    ${domains} =    Run    api-cli run module/${module_id}/list-domains --data '{}'
    Should Contain    ${domains}    ${TEST_DOMAIN}
    ${record} =    Run    redis-cli HGET module/${module_id}/srv/http/jmap url
    Should Be Equal    ${record}    http://${TEST_HOST}

Reconfigure Features And Reject Conflicting Ports
    ${output}    ${rc} =    Execute Command
    ...    api-cli run module/${module_id}/configure-module --data '{"features":{"smtp":true,"imap":true},"mail_ports":{"smtp":25250,"imaps":25250}}'
    ...    return_rc=True
    Should Not Be Equal As Integers    ${rc}    0
    Run    api-cli run module/${module_id}/configure-module --data '{"disable_caldav":true,"features":{"jmap":false}}'
    ${output} =    Run    api-cli run module/${module_id}/get-configuration --data '{}'
    ${config} =    Parse JSON    ${output}
    Should Be True    $config['disable_caldav']
    Should Not Be True    $config['features']['jmap']
    ${record} =    Run    redis-cli EXISTS module/${module_id}/srv/http/jmap
    Should Be Equal    ${record}    0
    Run    api-cli run module/${module_id}/configure-module --data '{"features":{"jmap":true}}'
    Wait Until Keyword Succeeds    1 min    3 sec    Check Health

Verify Secrets Stay In Protected Files
    ${output} =    Run    api-cli run module/${module_id}/get-configuration --data '{}'
    ${config} =    Parse JSON    ${output}
    Should Be True    $config['has_webmail_client_secret']
    Should Not Contain    ${config}    webmail_client_secret
    Should Not Contain    ${config}[smarthost]    password
    Run    runagent -m ${module_id} sh -c 'test "$(stat -c %a private/webmail)" = 600'
    Run    runagent -m ${module_id} sh -c 'test "$(stat -c %a private/admin.json)" = 600'
    Run    runagent -m ${module_id} sh -c 'test "$(stat -c %a private/maintenance.json)" = 600'
    Run    runagent -m ${module_id} sh -c 'test ! -e private/bootstrap && ! grep -q INBUXA_HTTP_BASIC_AUTH inbuxa.env'

Back Up Remove And Restore Inbuxa
    Run    api-cli run module/${module_id}/configure-module --data '{"features":{"smtp":true},"mail_ports":{"smtp":25250}}'
    SMTP Port Should Answer
    ${source_module} =    Set Variable    ${module_id}
    ${uuid} =    Run    runagent -m ${module_id} sh -c 'printf "%s" "$MODULE_UUID"'
    ${path} =    Set Variable    inbuxa/${uuid}
    ${endpoints} =    Run    api-cli run cluster/list-cluster-backup-endpoints
    ${endpoint} =    Evaluate    json.loads($endpoints)["endpoints"][0]["url"]    modules=json
    ${repo} =    Run
    ...    api-cli run cluster/add-backup-repository --data '{"name":"${BACKUP_REPO}","provider":"cluster","url":"${endpoint}","password":"","parameters":{}}'
    ${repo} =    Parse JSON    ${repo}
    ${job} =    Run
    ...    api-cli run cluster/add-backup --data '{"name":"inbuxa-ci","repository":"${repo}[id]","schedule":"daily","retention":1,"instances":["${module_id}"],"enabled":true}'
    ${backup_id} =    Evaluate    int($job)
    Run    api-cli run cluster/run-backup --data '{"id":${backup_id}}'
    Wait Until Keyword Succeeds    2 min    5 sec    Check Health
    ${restored} =    Run
    ...    api-cli run cluster/restore-module --data '{"repository":"${repo}[id]","path":"${path}","snapshot":"","node":1,"replace":true}'
    ${restored} =    Parse JSON    ${restored}
    Set Suite Variable    ${module_id}    ${restored}[module_id]
    Should Not Be Equal    ${module_id}    ${source_module}
    Wait Until Keyword Succeeds    2 min    5 sec    Check Health
    Wait Until Keyword Succeeds    1 min    3 sec    SMTP Port Should Answer
    Wait Until Keyword Succeeds    2 min    5 sec    Run    curl -fsS -H 'Host: ${TEST_HOST}' http://127.0.0.1/healthz/ready
    ${old_uuid} =    Run    redis-cli HGET cluster/module_uuid ${source_module}
    Should Be Empty    ${old_uuid}
    ${output} =    Run    api-cli run module/${module_id}/get-configuration --data '{}'
    ${config} =    Parse JSON    ${output}
    Should Be Equal    ${config}[mail_domain]    ${TEST_DOMAIN}
    Should Not Be True    $config['lets_encrypt']

Advertise SMTP Relay Only After A Trusted VPN Probe
    ${vpn} =    Run    redis-cli HGET node/1/vpn ip_address
    Should Not Be Empty    ${vpn}
    Run    ip address show to ${vpn} | grep -F '${vpn}/'
    ${key} =    Set Variable    module/${module_id}/srv/tcp/submission
    ${exists} =    Run    redis-cli EXISTS ${key}
    Should Be Equal    ${exists}    0
    Run    api-cli run module/${module_id}/configure-module --data '{"features":{"smtp":true,"cluster_relay":true},"mail_ports":{"smtp":25}}'
    ${trusted} =    Probe SMTP Recipient    ${vpn}    ${vpn}
    Should Be True    $trusted in ("250", "251")
    ${host} =    Run    redis-cli HGET ${key} host
    Should Be Equal    ${host}    ${vpn}
    ${port} =    Run    redis-cli HGET ${key} port
    Should Be Equal    ${port}    25
    ${relay_only} =    Run    redis-cli HGET ${key} relay_only
    Should Be Equal    ${relay_only}    1
    ${untrusted} =    Probe SMTP Recipient    127.0.0.1    127.0.0.1
    Should Be Equal    ${untrusted}    550
    Run    api-cli run module/${module_id}/configure-module --data '{"features":{"cluster_relay":false}}'
    ${exists} =    Run    redis-cli EXISTS ${key}
    Should Be Equal    ${exists}    0
    ${disabled} =    Probe SMTP Recipient    ${vpn}    ${vpn}
    Should Be Equal    ${disabled}    550

Remove Inbuxa Server
    Run    remove-module --no-preserve ${module_id}
    ${record} =    Run    redis-cli EXISTS module/${module_id}/srv/http/jmap
    Should Be Equal    ${record}    0

*** Keywords ***
Run
    [Arguments]    ${command}
    ${output}    ${error}    ${rc} =    Execute Command    ${command}    return_rc=True    return_stderr=True
    Should Be Equal As Integers    ${rc}    0    ${error}
    RETURN    ${output}

Parse JSON
    [Arguments]    ${output}
    ${result} =    Evaluate    json.loads($output)    modules=json
    RETURN    ${result}

Check Health
    Run    runagent -m ${module_id} sh -c 'curl -fsS "http://127.0.0.1:$TCP_PORT/healthz/live"'
    Run    runagent -m ${module_id} sh -c 'curl -fsS "http://127.0.0.1:$TCP_PORT/healthz/ready"'

SMTP Port Should Answer
    Run    python3 -c 'import socket; s = socket.create_connection(("127.0.0.1", 25250), 5); assert s.recv(128).startswith(b"220")'

Probe SMTP Recipient
    [Arguments]    ${address}    ${source}
    ${code} =    Run
    ...    python3 -c 'import smtplib,sys; s=smtplib.SMTP(sys.argv[1],25,"probe.example.net",timeout=20,source_address=(sys.argv[2],0)); s.ehlo(); assert s.mail("")[0]==250; print(s.rcpt("ns8-relay-check@example.net")[0]); s.quit()' ${address} ${source}
    RETURN    ${code}
