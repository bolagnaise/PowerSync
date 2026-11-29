<!-- release: v2.12.1896 -->
## An away car no longer holds back the other car's charging

After PowerSync changes a car's charging rate, it keeps some of your site's import headroom reserved for that car until it can confirm what the car is drawing. If the car finished charging and then left home before that was confirmed, the reservation could stay in place for many hours, and the other car could be refused with "site import headroom is below the configured 1A minimum". Once a car's own location has shown it away from home for two minutes, its reservation is now released.
