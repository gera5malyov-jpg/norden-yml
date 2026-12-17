<?php
// Run with php -n tests/ozonstocksync_commissions.php. Never use real credentials or cURL.
if (PHP_SAPI !== 'cli' || extension_loaded('curl')) throw new RuntimeException("Use PHP CLI with -n (no cURL extension)");
if (!function_exists('curl_init')) {
    define('CURLOPT_POST', 1);
    define('CURLOPT_RETURNTRANSFER', 2);
    define('CURLOPT_HTTPHEADER', 3);
    define('CURLOPT_POSTFIELDS', 4);
    define('CURLOPT_CONNECTTIMEOUT', 5);
    define('CURLOPT_TIMEOUT', 6);
    define('CURLINFO_HTTP_CODE', 7);
    function curl_init($url) {
        check($url === 'https://api-seller.ozon.ru/v5/product/info/prices', 'read-only endpoint');
        return (object)array('status'=>200);
    }
    function curl_setopt_array($ch, $opts) { $ch->opts = $opts; }
    function curl_getinfo($ch, $key) { return $ch->status; }
    function curl_error($ch) { return ''; }
    function curl_close($ch) {}
    function curl_exec($ch) {
        global $fail, $calls;
        $id = substr($ch->opts[CURLOPT_HTTPHEADER][1], strlen('Client-Id: '));
        $p = json_decode($ch->opts[CURLOPT_POSTFIELDS], true);
        $exact = $p['filter']['offer_id'] ?? array();
        $calls[] = array($id, $exact);
        if (in_array($id, $fail, true) && !empty($p['cursor'])) {
            $ch->status = 403;
            return '{}';
        }
        $items = array();
        $rates = array('chair'=>51, 'safe1'=>47, 'safe2'=>50, '12345'=>52);
        foreach ($rates as $offer=>$pct) {
            if ($exact ? !in_array((string)$offer, $exact, true) : ($offer === 12345 || !empty($p['cursor']))) continue;
            $items[] = array('offer_id'=>(string)$offer, 'acquiring'=>100,
                'commissions'=>array('sales_percent_rfbs'=>$id==='first' ? $pct : 60));
        }
        return json_encode(array('items'=>$items,'cursor'=>$exact || !empty($p['cursor']) ? '' : 'next'));
    }
}
class waException extends Exception {}
class waLog { public static function log($line, $file) {} }
class waModel {
    public $sql;
    public function query($sql, $args=array()) { $this->sql=$sql; return $this; }
    public function fetchAssoc() { return array('id'=>1,'type'=>'varchar'); }
    public function fetchAll() {
        if (strpos($this->sql, 'SELECT DISTINCT s.product_id')===0) {
            return array(array('product_id'=>1,'sku'=>'chair'),array('product_id'=>2,'sku'=>'safe1'),
                array('product_id'=>2,'sku'=>'safe2'),array('product_id'=>1,'sku'=>'12345'));
        }
        if (strpos($this->sql, 'SHOW COLUMNS FROM shop_product_features')===0) {
            return array(array('Field'=>'product_id'),array('Field'=>'feature_id'),array('Field'=>'value_varchar'));
        }
        if (strpos($this->sql, ' FROM shop_product_features WHERE ')!==false) {
            return array(array('product_id'=>1,'value_varchar'=>'офисное кресло'),array('product_id'=>2,'value_varchar'=>'сейф'));
        }
        throw new RuntimeException('Unexpected SQL: '.$this->sql);
    }
    public function getDataPath($path) { return $GLOBALS['tmp'].'/'.basename($path); }
}
function wa() { return new waModel(); }
function check($ok, $what) { if (!$ok) throw new RuntimeException('FAIL: '.$what); }
function invoke($obj, $method, ...$args) {
    $ref = new ReflectionMethod($obj,$method);
    if (PHP_VERSION_ID < 80100) $ref->setAccessible(true);
    return $ref->invokeArgs($obj,$args);
}
require dirname(__DIR__).'/webasyst/ozonstocksync/lib/classes/shopOzonstocksyncPluginSync.class.php';
$tmp = sys_get_temp_dir().'/ozs-test-'.bin2hex(random_bytes(6));
mkdir($tmp,0700);
$path = $tmp.'/rfbs_live_rates.json';
register_shutdown_function(function() use ($path,$tmp) { if (is_file($path)) unlink($path); rmdir($tmp); });
$settings = array('client_id'=>'first','client_id_2'=>'broken','client_id_3'=>'other',
    'api_key'=>'fake','api_key_2'=>'fake','api_key_3'=>'fake',
    'mappings'=>'m;1;1','mappings_2'=>'m;2;2','mappings_3'=>'m;3;3',
    'acquiring_percent'=>2,'target_margin_percent'=>21,'min_margin_percent'=>18,'round_step'=>5);
$sync = new shopOzonstocksyncPluginSync($settings);
$rates = array_fill(0,4,0.51);
$prices = invoke($sync,'calculatePrices',10000,$rates,'офисное кресло');
check($prices['price']===25745 && $prices['min_price']===25110,'51% plus 2% exactly once');
$zero = new shopOzonstocksyncPluginSync(array('acquiring_percent'=>0)+$settings);
check(invoke($zero,'calculatePrices',10000,$rates)['price']===24695,'configured zero respected');
check(invoke($sync,'calculatePrices',1000,$rates)['price']===3195,'low-cost markup retained');
echo "PASS price and minimum with acquiring\n";
$calls = array();
$fail = array('broken');
file_put_contents($path,json_encode(array('by_type'=>array('офисное кресло'=>array(
    array('account'=>1,'offer_id'=>'12345','percent'=>54))))));
$result = $sync->refreshCommissions();
$cache = json_decode(file_get_contents($path),true);
check($result['offers']===7 && $result['types']===2,'first and third only, plus exact numeric SKU');
check(count($result['failed_accounts'])===1 && $result['failed_accounts'][2]===403,'failed cabinet visible');
check($cache['types']['офисное кресло']['count']===3,'no partial rows from broken cabinet');
check(invoke($sync,'getCommissionForTip','офисное кресло')===array_fill(0,4,0.52),'confirmed maximum for primary');
check(invoke($sync,'getCommissionForTip','сейф')===array_fill(0,4,0.50),'variable rate, no cross-seller contamination');
check(!invoke($sync,'getCommissionForTip','стул'),'no static fallback');
$live=invoke($sync,'fetchLiveRfbsRates',array('safe1','safe2'),array('name'=>'one','client_id'=>'first','api_key'=>'fake'));
check($live['safe1']===0.47 && $live['safe2']===0.50,'live price per offer');
echo "PASS separate sellers, exact recheck, per-offer and creation rates\n";
$other=new shopOzonstocksyncPluginSync(array('client_id'=>'swapped')+$settings);
check(!invoke($other,'getCommissionForTip','сейф'),'changed primary identity');
$old = file_get_contents($path);
$fail = array('first','other','broken');
try { $sync->refreshCommissions(); throw new RuntimeException('expected refresh failure'); }
catch (waException $e) { check(file_get_contents($path)===$old,'preserve snapshot if all fail'); }
$cache['updated_at']=time()-86401;
file_put_contents($path,json_encode($cache));
check(!invoke(new shopOzonstocksyncPluginSync($settings),'getCommissionForTip','сейф'),'stale snapshot rejected');
$fail=array('first','broken');
$other=new shopOzonstocksyncPluginSync($settings);
$other->refreshCommissions();
check(!invoke($other,'getCommissionForTip','сейф'),'secondary only must not supply primary rates');
echo "PASS snapshot protections\n";
